#!/usr/bin/env python3
"""SYRD-1091: what OpenRouter refuses a role on a free model becomes the board's hold, for the roles on that allowance.

SYRD-644's setting: a production-built board, the real listener, gate and hook program. App, Ops and Main are Hermes
panes. App and Ops run a `:free` model with one key; Main's record, where it has one, is from another key. The records
are written by the proxy itself (`openrouter_proxy`), from the answers openrouter.ai documents.

* `daily`: App's spent day holds App until the reset OpenRouter gave, and Ops, on the same account; not Main on a paid
  model. The Director is told once, with the requests left. An answered request on the account ends both holds.
* `reset`: at the reset the role gets one fresh try. The old refusal does not hold it again; a new one does.
* `credit`: a 402 has no reset. It holds the role for the recheck time and tells the Director a person is needed; a role
  with another key is not held for it.
* `nothing`: a busy provider, the per-minute limit, a refusal another process recorded, and a request answered after
  the refusal hold nothing.
* `allowance`: which target is on the allowance, the same in Python and SQL, and what a hold on it means for each.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
os.environ["TICKET_BOARD_QUOTA_HOLD_GRACE_SECONDS"] = "1"
os.environ["TICKET_BOARD_QUOTA_HOLD_RECHECK_SECONDS"] = "600"

import provider_quota_hold_test as rigs  # noqa: E402
from scripts.ticket_board import openrouter_free, openrouter_proxy, provider_fallback  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

CHECKS = 0
MODEL = "z-ai/glm-5.3:free"
CASES = ("daily", "reset", "credit", "nothing", "allowance")
HERMES = ("main", "app", "ops")
rigs.RUNTIMES.update(dict.fromkeys(HERMES, "hermes"))
_workflow = rigs.workflow


def workflow(root: Path) -> dict:
    document = _workflow(root)
    for role in document["roles"]:
        if role["name"] in HERMES:
            role["runtime"] = "hermes"
    return document


rigs.workflow = workflow


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def refusal(status: int, name: str = "", *, reset: float | None = None, source: str = "") -> dict:
    """OpenRouter's answer, as the proxy reads it."""
    headers = {"X-RateLimit-Reset": str(int(reset * 1000))} if reset is not None else {}
    message = f"Rate limit exceeded: {name}" if name else "Insufficient credits" if status == 402 else "Provider returned error"
    error = {"message": message, "code": status, "metadata": {"headers": headers, "limit_source": source}}
    return openrouter_free.classify(status, headers, error, now=time.time())


class Free:
    """The panes' own proxies, as far as the board sees them: the record each keeps."""

    def __init__(self, rig: "rigs.Rig") -> None:
        self.rig = rig
        self.proxies = {role: self.proxy(role) for role in ("app", "ops")}

    def proxy(self, role: str, key: str = "sk-or-ONE", *, pid: int = 0) -> openrouter_proxy.OpenRouterProxy:
        pane = self.rig.providers[role]
        found = openrouter_proxy.OpenRouterProxy(
            key=key, owner_pid=pid or pane.pid, owner_start=pane.ticks, model=MODEL, upstream="http://127.0.0.1:9",
            record_path=openrouter_free.record_path(self.rig.state_dir, rigs.TARGETS[role]))
        found._note(free_requests={"used": 999, "limit": 1000, "remaining": 1, "read_at": time.time()})
        return found

    def refuse(self, role: str, what: dict) -> float:
        ended = self.proxies[role]._refuse(MagicMock(), what)
        self.hook(role, "idle", openrouter_free.DEAD_TURN_SOURCE)
        return ended

    def answer(self, role: str) -> None:
        now = time.time()
        self.proxies[role]._note(answered={"at": now + 0.01, "started_at": now})
        self.hook(role, "idle", "hermes.on_session_end")

    def hook(self, role: str, state: str, source: str) -> None:
        self.rig.providers[role].run(
            [sys.executable, str(rigs.HOOK), state, "--source", source, "--target", rigs.TARGETS[role], "--state-dir",
             str(self.rig.state_dir), "--session-dir", str(self.rig.session_dir)],
            json.dumps({"session_id": f"s-{role}"}), {"PATH": os.environ["PATH"], "HOME": str(self.rig.root)})

    def holds(self) -> dict[str, tuple[str, str]]:
        rows = json.loads(self.rig.sql(
            "SELECT coalesce(json_object_agg(role, json_build_array(state, coalesce(end_reason, ''))), '{}') FROM "
            "(SELECT DISTINCT ON (role) role, state, end_reason FROM ticket_board.provider_quota_holds "
            "ORDER BY role, id DESC) h;"))
        return {role: tuple(value) for role, value in rows.items()}

    def target_held(self, allowance: str, runtime: str = "hermes") -> bool:
        return json.loads(self.rig.sql(
            f"SELECT ticket_board.provider_target_hold_until('{runtime}', '{allowance}', clock_timestamp())::text;"))["held"]

    def work(self, *roles: str) -> None:
        for number, role in enumerate(roles, 1):
            self.rig.start(f"PGU-{number}", role)
        end = time.monotonic() + 30
        while not all(self.rig.to(role, 0) for role in roles) and time.monotonic() < end:
            self.rig.passes(0.1)
        check(all(self.rig.to(role, 0) for role in roles), f"the work was handed over: {self.rig.sends}")


def daily(rig: "rigs.Rig") -> None:
    free = Free(rig)
    free.work("app", "ops", "main")
    day = openrouter_free.next_utc_day(time.time())
    mark = time.monotonic()
    check(free.refuse("app", refusal(429, "free-models-per-day-high-balance. ", reset=day)) == openrouter_proxy.DEAD_TURN_SECONDS, "the turn ends there")
    rig.passes(1.0)
    check(free.holds() == {"app": ("held", ""), "ops": ("held", "")}, f"App, and Ops with the same key; not Main: {free.holds()}")
    app, ops = rig.hold("app"), rig.hold("ops")
    check(app["evidence"]["limit"] == "openrouter_free" and app["evidence"]["source"] == "openrouter.proxy", app)
    check(rig.sql("SELECT extract(epoch FROM reset_at)::bigint FROM ticket_board.provider_quota_holds WHERE role = 'app';")
          == str(int(day)), f"until the reset OpenRouter gave: {app['reset_at']}")
    check("free requests for today are used up (1 of 1000 free requests left today)" in app["evidence"]["message"],
          f"with the count of the day: {app['evidence']['message']}")
    check(ops["evidence"]["source"] == "openrouter.shared_account" and ops["reset_at"] == app["reset_at"]
          and "shares app's account" in ops["evidence"]["message"], ops)
    told = [m for m in rig.about("app", mark) if "out of quota (openrouter_free)" in m]
    check(len(told) == 1 and not [m for m in rig.about("ops", mark) if "ops's hermes account is out of quota" in m],
          f"the Director hears of it once: {rig.about('app', mark)}")
    check(free.target_held("openrouter_free") and not free.target_held(""), "a paid or local Hermes model is not held for it")
    shown = json.dumps(rig.status())
    check("free requests left today" in shown and "openrouter_free" in shown, shown)

    rig.act("PGU-1", "add_comment", text="Director: any news?")
    rig.passes(1.0)
    check(not rig.to("app", mark) and not rig.to("ops", mark), f"nothing goes to a held role: {rig.sends}")

    free.answer("ops")  # the account bought credit, or OpenRouter's day began: a request sent since was answered
    rig.passes(1.5)
    check(free.holds() == {"app": ("ended", "account_answered"), "ops": ("ended", "account_answered")}
          or free.holds() == {"app": ("ended", "account_answered"), "ops": ("ended", "recovered")},
          f"it ends the hold of every role on the account: {free.holds()}")
    check(any("new comment" in m for m in rig.to("app", mark)), f"and what waited for App goes: {rig.to('app', mark)}")
    rig.passes(1.0)
    check(rig.sql("SELECT count(*) FROM ticket_board.provider_quota_holds;") == "2", "App's old refusal begins no other hold")


def reset(rig: "rigs.Rig") -> None:
    free = Free(rig)
    free.work("app")
    free.refuse("app", refusal(429, "free-models-per-day. ", reset=time.time() + 4))
    rig.passes(0.8)
    check(free.holds()["app"] == ("held", ""), free.holds())
    mark = time.monotonic()
    check(not rig.to("app", mark - 0.8), "held until the reset")
    rig.passes(6.0)
    check(free.holds()["app"][0] in ("released", "ended") and rig.to("app", mark), f"then released, with a fresh try: {free.holds()}")
    rig.passes(1.0)
    check(rig.sql("SELECT count(*) FROM ticket_board.provider_quota_holds WHERE state = 'held';") == "0",
          "the refusal of before does not hold it again")
    free.refuse("app", refusal(429, "free-models-per-day. ", reset=openrouter_free.next_utc_day(time.time())))
    rig.passes(1.0)
    check(free.holds()["app"] == ("held", ""), f"a new one does: {free.holds()}")


def credit(rig: "rigs.Rig") -> None:
    free = Free(rig)
    free.proxies["ops"] = free.proxy("ops", "sk-or-ANOTHER")
    free.work("app", "ops")
    mark = time.monotonic()
    check(free.refuse("app", refusal(402, source="openrouter_credits")) == openrouter_proxy.DEAD_TURN_SECONDS, "the turn ends there")
    rig.passes(1.0)
    check(free.holds() == {"app": ("held", "")}, f"App alone: {free.holds()}")
    hold = rig.hold("app")
    left = float(rig.sql("SELECT extract(epoch FROM deadline - clock_timestamp()) FROM ticket_board.provider_quota_holds;"))
    check(hold["reset_at"] is None and 500 < left <= 600, f"no reset is claimed, and it is looked at again: {hold}")
    told = [m for m in rig.about("app", mark) if "a person has to look at the account's balance" in m]
    check(len(told) == 1 and "HTTP 402" in told[0], f"the Director is told what it needs: {rig.about('app', mark)}")


def nothing(rig: "rigs.Rig") -> None:
    free = Free(rig)
    free.work("app", "ops")
    # Refused for the whole of the wait: the turn ends, nothing is held.
    check(free.refuse("app", refusal(429)) == openrouter_proxy.DEAD_TURN_SECONDS, "a provider busy all along ends the turn")
    free.refuse("ops", refusal(429, "free-models-per-min. ", reset=time.time() + 20))
    rig.passes(1.0)
    check(free.holds() == {}, f"a busy provider and the per-minute limit hold nobody: {free.holds()}")
    free.proxies["app"] = free.proxy("app", pid=os.getpid())
    free.refuse("app", refusal(429, "free-models-per-day. "))
    rig.passes(1.0)
    check(free.holds() == {}, f"nor does what another process's proxy recorded: {free.holds()}")
    free.proxies["app"] = free.proxy("app")
    free.refuse("app", refusal(429, "free-models-per-day. "))
    free.answer("app")
    rig.passes(1.0)
    check(free.holds() == {}, f"nor a refusal that an answer followed: {free.holds()}")


def allowance(rig: "rigs.Rig") -> None:
    free = Free(rig)
    for runtime, model, expected in (
            ("hermes", MODEL, "openrouter_free"), ("Hermes", " Z-AI/GLM-5.3:FREE ", "openrouter_free"), ("hermes", "z-ai/glm-5.3", ""),
            ("hermes", "Qwen/Qwen3.8-27B", ""), ("hermes", "", ""), ("hermes", "glm:free", ""), ("codex", MODEL, ""), ("claude", MODEL, "")):
        said = rig.sql(f"SELECT ticket_board.provider_allowance('{runtime}', '{model}', '');")
        check(said == provider_fallback.provider_allowance(runtime, model) == expected, (runtime, model, said, expected))
    free.refuse("app", refusal(429, "free-models-per-day. "))
    rig.passes(0.6)
    check(free.target_held("openrouter_free"), "the allowance is held")
    check(not free.target_held("") and not free.target_held("", "codex"), "and nothing else is")
    # A role that a fallback has taken off the allowance may come back once the account answers.
    rig.sql("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'fallback_switched', "
            "ended_at = clock_timestamp() WHERE role = 'app';")
    check(free.target_held("openrouter_free"), "a switched role's old target stays held until the reset")
    free.answer("ops")
    rig.passes(0.6)
    check(not free.target_held("openrouter_free"), f"until the account answers: {free.holds()}")
    rig.sql("INSERT INTO ticket_board.provider_quota_holds (role, runtime, generation, state, deadline, evidence, evidence_at) "
            "SELECT 'main', 'hermes', generation, 'held', clock_timestamp() + interval '1 hour', '{}', clock_timestamp() "
            "FROM ticket_board.role_runtime_assignments WHERE role = 'main';")
    check(free.target_held("") and not free.target_held("openrouter_free"), "a hold on another Hermes allowance is not this one's")


def run_case(name: str) -> None:
    rigs.nl.TicketBoardNotifyListener._wait_for_notification = lambda _self, _conn: False
    with temporary_cluster(prefix="s1091h", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="s1091h.") as raw:
        tmp = Path(raw)
        (tmp / "state").mkdir(), (tmp / "sessions").mkdir()
        rig = rigs.Rig(cluster, tmp / "state", tmp / "sessions")
        try:
            globals()[name](rig)
        finally:
            rig.close()


def main() -> int:
    if sys.argv[1:]:
        for name in sys.argv[1:]:
            run_case(name)
            print(f"{name}: {CHECKS} checks ok")
        return 0
    # They share nothing, so they run side by side: each its own process, board and panes.
    # Their output goes to files: a case that fails in its setup leaves panes behind that would hold a pipe open.
    with tempfile.TemporaryDirectory(prefix="s1091o.") as raw:
        logs = {name: Path(raw) / name for name in CASES}
        runs = []
        for name, log in logs.items():
            with log.open("w") as out:
                runs.append((name, rigs.subprocess.Popen([sys.executable, "-B", __file__, name], stdout=out, stderr=out,
                                                         stdin=rigs.subprocess.DEVNULL)))
        ended = {name: run.wait() for name, run in runs}
        done = [(name, logs[name].read_text(), code) for name, code in ended.items()]
    for name, said, code in done:
        print(said.strip().splitlines()[-1] if code == 0 else f"{name}: FAILED\n{said[-3000:]}")
    failed = [name for name, _said, code in done if code]
    print(f"openrouter_free_hold_test: {'FAILED ' + ', '.join(failed) if failed else 'ok'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
