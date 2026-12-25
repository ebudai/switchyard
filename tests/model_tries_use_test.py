#!/usr/bin/env python3
"""SYRD-1102: what a round used is measured, or left unknown.

Claude's by the price of each model that answered, over a real listener pass; a free Hermes role's from Hermes's own
store, and the time its provider had no room; agy's from two readings of its weekly allowance.
"""

from __future__ import annotations

import json
import math
import sqlite3
import sys
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import psycopg  # noqa: E402
import ticket_usage_counted_test as counted  # noqa: E402
from model_tries_board import HAIKU, OPUS, SONNET, Repo, Tries, check  # noqa: E402
from review_trial_board import run  # noqa: E402
from scripts.ticket_board import agy_usage, complexity_usage, hermes_usage, model_cost, model_outcomes, model_tries, openrouter_free  # noqa: E402

#: One answer of `said`: 2 input, 100 cached, 10 written for five minutes and 5 output tokens.
ANSWER = {SONNET: (2 * 2 + 100 * .1 + 10 * 2.5 + 5 * 10) * 1e-6, HAIKU: (2 * .1 + 100 * .01 + 10 * .125 + 5 * .5) * 1e-6}
near = lambda one, two: one is not None and math.isclose(one, two, rel_tol=1e-6)  # noqa: E731


def of(board, ticket: str, role: str = "main") -> list[dict]:
    return json.loads(board.sql("SELECT coalesce(json_agg(json_build_object('round', round, 'usd', rated_usd, 'waited', waited_seconds, "
                                "'tokens', array[input_tokens, cached_input_tokens, cache_write_tokens, output_tokens], 'calls', model_calls, "
                                f"'points', allowance_points) ORDER BY round), '[]') FROM ticket_board.ticket_token_usage WHERE ticket_id = '{ticket}' AND role = '{role}';"))


def claude(cluster, root: Path) -> None:
    desk = counted.Desk(cluster, "claude", root / "home")
    board, now = desk.board, counted.now
    try:
        ticket = counted.new_ticket(board, "Rated", assignee="main")
        desk.pane("main", "s1")
        desk.handed(ticket, "main")
        at = now() + timedelta(seconds=1)
        desk.transcript("s1", counted.said(at, "a", model=SONNET), counted.said(at, "b", model=SONNET))
        desk.transcript("s1", counted.said(at, "c", model=HAIKU), agent="agent-1.jsonl")
        desk.look()
        check(near(of(board, ticket)[0]["usd"], 2 * ANSWER[SONNET] + ANSWER[HAIKU]), ("a subagent at its own model's price", of(board, ticket)))
        desk.transcript("s1", counted.said(at, "a", model=SONNET), counted.said(at, "b", model=SONNET), counted.said(at, "d", model=SONNET))
        desk.look()
        check(near(of(board, ticket)[0]["usd"], 3 * ANSWER[SONNET] + ANSWER[HAIKU]), "it goes on")
        desk.transcript("s1", counted.said(at, "a", model=SONNET), counted.said(at, "e", model="claude-new-7"))
        desk.look()
        check(of(board, ticket)[0]["usd"] is None and of(board, ticket)[0]["calls"] == 3, ("one answer without a price", of(board, ticket)))
        window = complexity_usage.parse_claude_usage(complexity_usage.find_session_transcript("claude", "s1", home=desk.home),
                                                     since=(at + timedelta(hours=1)).timestamp(), until=(at + timedelta(hours=2)).timestamp())
        check(window["rated_usd"] == 0 and window["model_calls"] == 0, "a round without an answer used nothing, and that is known")
    finally:
        board.close()


def store(path: Path, *rows: tuple) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, parent_session_id TEXT, model TEXT, input_tokens INTEGER, output_tokens "
                 "INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER, reasoning_tokens INTEGER, api_call_count INTEGER)")
    conn.executemany("INSERT OR REPLACE INTO sessions VALUES (?, ?, 'x:free', ?, ?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()


def hermes(cluster, root: Path) -> None:
    model = "nvidia/nemotron-4:free"
    desk = counted.Desk(cluster, "hermes", root / "hermes-home")
    board, panes = desk.board, root / "panes"
    try:
        counted.registered(desk, "main", panes)
        db = panes / "roles" / "hermes-homes" / "main" / "state.db"
        desk.listener.role_runtimes["main"] = "hermes"
        ticket = counted.new_ticket(board, "Free", assignee="main")
        began = time.time()
        board.sql("INSERT INTO ticket_board.ticket_role_sessions (ticket_id, role, runtime, model, session_id) "
                  f"VALUES ('{ticket}', 'main', 'hermes', '{model}', 'h1');")
        desk.look()
        check(of(board, ticket) == [], "Hermes's store does not know it yet")
        store(db, ("h1", None, 100, 10, 1000, 5, 3, 4), ("h2", "h1", 50, 5, 500, 0, 0, 2), ("other", None, 9, 9, 9, 9, 9, 9))
        record = openrouter_free.record_path(desk.state, desk.targets["main"])
        openrouter_free.write_record(record, {"waits": [[began + 1, began + 41], [began + 11, began + 61], [began - 90, began - 30]], "waiting": None})
        with mock.patch.object(complexity_usage.time, "time", lambda: began + 100):
            desk.look()
        first = of(board, ticket)[0]
        check(first["tokens"] == [150, 1500, 5, 15] and first["calls"] == 6, ("with the session its shortening began", first))
        check(first["usd"] is None and 59 <= first["waited"] <= 60.5, ("no dollars; two waits at once are one", first))
        openrouter_free.write_record(record, {"waits": [], "waiting": None})  # the pane was relaunched
        store(db, ("h2", "h1", 60, 5, 500, 0, 0, 3))
        desk.look()
        check(of(board, ticket)[0]["tokens"][0] == 160 and of(board, ticket)[0]["waited"] == first["waited"], "a new pane's record takes nothing away")
        board.sql("INSERT INTO ticket_board.ticket_role_sessions (ticket_id, role, runtime, model, session_id) "
                  f"VALUES ('{ticket}', 'main', 'hermes', '{model}', 'h1');")
        store(db, ("h2", "h1", 100, 25, 900, 0, 0, 8))
        desk.look()
        one, two = of(board, ticket)
        check(one["tokens"][0] == 160 and two["tokens"] == [40, 400, 0, 20] and two["calls"] == 5, ("the second round is what was added", one, two))
        check(hermes_usage.totals(panes / "roles" / "main", "nobody") is None and hermes_usage.totals(None, "h1") is None, "not known")
        store(db, ("h3", None, None, 1, 1, 1, 1, 1))
        check(hermes_usage.totals(panes / "roles" / "main", "h3") is None, "a missing count is no zero")
        check(hermes_usage.since({k: 5 for k in hermes_usage.KEYS}, [{k: None for k in hermes_usage.KEYS}]) is None, "nor what follows one")
        check(hermes_usage.since({k: 5 for k in hermes_usage.KEYS}, [{k: 6 for k in hermes_usage.KEYS}]) is None, "nor a negative")
        paid = counted.new_ticket(board, "Paid", assignee="main")
        board.sql("INSERT INTO ticket_board.ticket_role_sessions (ticket_id, role, runtime, model, session_id) "
                  f"VALUES ('{paid}', 'main', 'hermes', 'openai/gpt-6', 'other');")
        desk.look()
        check(of(board, paid) == [], "a paid one is not measured")
    finally:
        board.close()
    waits = {"waits": [[10, 20], [15, 30], [50, 60]], "waiting": {"since": 70, "why": "x"}}
    check(openrouter_free.waited(waits, 0, None, now=75) == 35 and openrouter_free.waited(waits, 25, 55, now=75) == 10, "overlap and window")
    check(openrouter_free.waited({}, 0, None, now=5) == 0, "none")


WEEK = "2026-12-30T00:00:00Z"


def answer(gemini: float, claude_left: float, *, reset: str = WEEK) -> str:
    bucket = lambda name, window, left: {"id": f"{name}-{window}", "window": window, "remaining_fraction": left, "reset_time": reset}  # noqa: E731
    return json.dumps({"status": "SUCCESS", "command": {"data": {"groups": [
        {"name": "Gemini models", "buckets": [bucket("gemini", "5h", 0.99), bucket("gemini", "weekly", gemini)]},
        {"name": "Claude models", "buckets": [bucket("3p", "weekly", claude_left)]}]}}})


def agy(cluster, root: Path) -> None:
    reading = agy_usage.parse_usage_json(answer(0.75, 0.0), read_at=5.0)
    check(reading.allowance("gemini").week_left == 0.75 and reading.allowance("gemini").out is False, reading)
    check(reading.allowance("claude").week_left == 0.0 and reading.allowance("claude").out is True and reading.allowance("claude").week_reset_at > 1.7e9, reading)
    odd = json.loads(answer(0.5, 0.5))
    odd["command"]["data"]["groups"][0]["buckets"][1].pop("remaining_fraction")
    check(agy_usage.parse_usage_json(odd, read_at=5.0).allowance("gemini").week_left is None, "not said")

    board = Tries(cluster, "agy", Repo(root / "agy"), fallbacks=[{"runtime": "agy", "model": "gemini-4-neon-medium"}])
    try:
        # The listener's own pass reads it, and again only when the reading is old.
        asked = []
        board.gate.agy_usage_reader = lambda: asked.append(1) or answer(0.8, 0.8)
        for _ in range(2):
            board.settle(root)
        kept = board.sql("SELECT string_agg(allowance || ' ' || remaining, ',' ORDER BY allowance) FROM ticket_board.allowance_readings;")
        check(len(asked) == 1 and kept == "agy:claude 0.8,agy:gemini 0.8", (asked, kept))
        board.set(enabled=False)
        agy_usage.tracker_for(board.gate).reading = None
        board.settle(root)
        check(len(asked) == 1, "with the tries off it asks nothing")
        board.set(enabled=True)
        board.sql("DELETE FROM ticket_board.allowance_readings; INSERT INTO ticket_board.model_try_levels (level, state) VALUES "
                  "(2, '{\"best\": {}, \"before\": {}, \"cheaper\": [[\"plan:agy-gemini\", \"plan:claude\", \"agy|gemini-4-neon-low|\"]]}');")
        board.agy_left()

        def points(before: tuple, after: tuple, *, spoil: str = "") -> float | None:
            """A round of half an hour with these readings: (minutes before it or after it, left, reset)."""
            ticket = board.new(2)
            check(board.start(ticket)[0] == "agy", board.now_on("main"))
            board.submit(ticket)
            board.audited(ticket)  # it goes back, so that the next one can take its place
            board.do(ticket, "audit_kick_back", "audit", reason="again", problems=1, review_effort="normal", needed_complexity=2)
            board.sql("DELETE FROM ticket_board.allowance_readings; "
                      f"UPDATE ticket_board.ticket_role_sessions SET recorded_at = clock_timestamp() - interval '60 minutes', "
                      "handed_at = clock_timestamp() - interval '60 minutes' "
                      f"WHERE ticket_id = '{ticket}'; "
                      f"UPDATE ticket_board.ticket_stage_periods SET left_at = clock_timestamp() - interval '30 minutes', entered_at = clock_timestamp() - interval '61 minutes' "
                      f"WHERE ticket_id = '{ticket}' AND kind = 'implementation' AND left_at IS NOT NULL;"
                      "INSERT INTO ticket_board.ticket_token_usage (ticket_id, role, round, runtime, model, allowance_bucket, usage_source) "
                      f"VALUES ('{ticket}', 'main', 1, 'agy', 'gemini-4-neon-low', 'agy:gemini', 'allowance') ON CONFLICT DO NOTHING;")
            for minutes, left, reset in ((60 + before[0], *before[1:]), (30 - after[0], *after[1:])):
                board.sql(f"SELECT ticket_board.note_allowance_reading('agy:gemini', {left}, clock_timestamp() + interval '{reset}', "
                          f"clock_timestamp() - interval '{minutes} minutes');", board.listener_url)
            if spoil:
                board.sql("INSERT INTO ticket_board.ticket_role_sessions (ticket_id, role, runtime, model, model_family, session_id, recorded_at) VALUES "
                          f"('{ticket}', 'app', '{spoil.split()[0]}', '{spoil.split()[1]}', '{spoil.split()[2]}', 'x', clock_timestamp() - interval '40 minutes');")
            board.sql("SELECT ticket_board.settle_allowance_points();", board.listener_url)
            found = of(board, ticket)[0]["points"]
            board.sql(f"DELETE FROM ticket_board.ticket_role_sessions WHERE ticket_id = '{ticket}';")
            return found

        week = "3 days"
        check(near(points((2, 0.8, week), (3, 0.775, week)), 2.5), "two and a half points of the week")
        check(points((2, 0.8, week), (3, 0.8, week)) == 0, "nothing one could see, which was measured")
        check(points((20, 0.8, week), (3, 0.775, week)) is None, "the reading before it is too old")
        check(points((2, 0.8, week), (20, 0.775, week)) is None, "the one after it too late")
        check(points((2, 0.8, "1 hour"), (3, 0.99, "7 days")) is None, "a new week began")
        check(points((2, 0.8, week), (3, 0.0, week)) is None, "it ran out, so how much it needed is not known")
        check(points((2, 0.8, week), (3, 0.775, week), spoil="agy gemini-4-neon-high gemini") is None, "another role used it meanwhile")
        check(near(points((2, 0.8, week), (3, 0.775, week), spoil="agy claude-opus-5-5-high claude"), 2.5), "the other allowance is another")
        check(near(points((2, 0.8, week), (3, 0.775, week), spoil="claude claude-opus-5-6 claude"), 2.5), "and so is another CLI")
    finally:
        board.close()


def the_relaunch(_cluster, root: Path) -> None:
    """A level started on another CLI is a relaunch like a fallback's: trusted folder, and the credits' billing with it."""
    from scripts import provider_fallback_switch, role_restart, team_launcher
    import commercial_project_test as project

    role = project._role(root, cli=["claude"], model=OPUS, model_arg="--model", env={}, live_commands=["claude"])
    config = SimpleNamespace(project="demo", board_url="http://127.0.0.1:1", run_as_user="nobody-here", role_state_isolation=False,
                             roles=[role], session_dir=root / "sessions")
    declared = {"name": "main", "active": True, "ephemeral": True, "runtime": "claude", "kind": "implementer"}
    seen = []

    def preflight(_config, target, **kwargs):
        seen.append((target.cli[0], target.model, kwargs["check_trust"], target.env.get("SWITCHYARD_ROLE_BILLING")))
        return ["stopped here"]

    for runtime, model, billing in (("claude", HAIKU, ""), ("agy", "gemini-4-neon-low", ""), ("claude-sdk", HAIKU, "api_credits")):
        with mock.patch.object(role_restart, "board_facts", lambda *a, **k: {"declared": declared, "leases": [], "workflow": {}, "registration": {}}), \
                mock.patch.object(role_restart, "_lock", lambda *a: SimpleNamespace(close=lambda: None)), \
                mock.patch.object(team_launcher, "role_process_runner_for", lambda *a, **k: None), \
                mock.patch.object(team_launcher, "pane_pid_for_role", lambda *a, **k: None), mock.patch.object(role_restart, "launch_preflight", preflight):
            said = provider_fallback_switch.switch_role(config, config_path=root / "demo.json", role_name="main", action="apply-model", runtime=runtime,
                                                        model=model, effort="", billing=billing, pane_state_dir=root / "state")
        check(said["detail"] == "stopped here", said)
    check(seen == [("claude", HAIKU, False, None), ("agy", "gemini-4-neon-low", True, None), ("claude-sdk", HAIKU, True, "api_credits")], seen)


def the_command(_cluster, _root: Path) -> None:
    """What the listener runs for it."""
    from scripts.ticket_board import complexity_session as session

    ran = []
    environ = {"TICKET_BOARD_PROCESS_AUTHORITY": "1", "HOME": "/nowhere"}
    for source, runtime, billed in (("claude", "claude-sdk", True), ("", "claude-sdk", False), ("claude", "agy", False)):
        clear = SimpleNamespace(project="demo", ledger=SimpleNamespace(requeue=lambda *a, **k: None))
        meta = {"ticket_id": "PGU-1", "target_role": "main", "notification_id": 1, "attempts": 1, "base_rt": runtime, "target_model": "m",
                "target_effort": "", "from_runtime": source}
        spawn = lambda cmd, **_k: ran.append(cmd) or SimpleNamespace()  # noqa: E731
        with mock.patch.object(session, "_project_config_path", lambda *_a: Path("/nowhere/demo.json")):
            check(session._launch_switch(clear, None, meta, environ=environ, spawn=spawn) is False, "started")
        check((ran[-1][-2:] == ["--billing", "api_credits"]) is billed, ran[-1])


def readiness(_cluster, root: Path) -> None:
    """Signed in, or not offered."""
    free = lambda *_a, **_k: {"held": False}  # noqa: E731
    with mock.patch.object(model_tries.provider_fallback, "_target_hold", free):
        home = root / "ready"
        home.mkdir()
        ready = lambda way: model_tries.ready(None, None, None, way, "m", home=home)  # noqa: E731
        check(not any(map(ready, model_cost.WAYS)), "nothing here")
        (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationRateLimitTier": "default_claude_pro"}}))
        (home / ".hermes").mkdir()
        (home / ".hermes" / ".env").write_text("OTHER=1\nOPENROUTER_API_KEY=\n")
        check(ready(model_cost.CLAUDE_PLAN) and not ready(model_cost.FREE), "an empty key is none")
        (home / ".hermes" / ".env").write_text("export OPENROUTER_API_KEY='k'\n")
        check(ready(model_cost.FREE), "with a key")
        with mock.patch.object(model_tries.api_credits, "read_api_credits_key", lambda: "k"):
            check(ready(model_cost.CREDITS), "the credits' key")
    with mock.patch.object(model_tries.provider_fallback, "_target_hold", lambda *_a, **k: {"held": k.get("billing") == "api_credits"}), \
            mock.patch.object(model_tries.api_credits, "read_api_credits_key", lambda: "k"):
        check(not ready(model_cost.CREDITS) and ready(model_cost.CLAUDE_PLAN), "used up until they are back, and only they")


def one_ticket(*rounds: dict) -> dict:
    """Two rounds on the work, each reviewed on the Claude plan for a dollar."""
    base = {"role": "main", "audits": False, "runtime": "claude", "model": HAIKU, "effort": "high", "family": "claude", "fallback": False, "at": 0.0,
            "commit_only": False, "partial": False, "calls": 5, "tokens": 100, "cost_usd": None, "input_tokens": 10, "cached_tokens": 0,
            "cache_write_tokens": 0, "output_tokens": 90, "rated_usd": None, "allowance_points": None, "waited_seconds": None}

    def full(**more) -> dict:
        one = {**base, **more}
        return {**one, "models": [{"model": one["model"], "effort": one["effort"]}], "counted_model": one["model"], "counted_effort": one["effort"]}

    stay = lambda kind, role, at, to: {"kind": kind, "role": role, "handed": at, "left": at + 900, "to": to}  # noqa: E731
    look = lambda action, at: {"action": action, "at": at, "problems": 0, "missed": None, "base": None}  # noqa: E731
    audits = [full(role="audit", audits=True, model=OPUS, at=at, rated_usd=1.0) for at in (2000.0, 4000.0)]
    return {"id": "PGU-1", "commit": True, "done_at": 9000.0, "level": 1, "ratings": [], "measured": True, "publisher_returns": [], "history": None,
            "rounds": sorted([*(full(at=at, **more) for at, more in zip((1000.0, 3000.0), rounds)), *audits], key=lambda r: r["at"]),
            "answers": [look("audit_kick_back", 2900.0), look("audit_sign_off", 4900.0)],
            "stays": [stay("implementation", "main", 1000.0, "review"), stay("review", "audit", 2000.0, "implementation"),
                      stay("implementation", "main", 3000.0, "review"), stay("review", "audit", 4000.0, "final"), stay("final", "director", 5000.0, "done")]}


def what_each_part_paid(_cluster, _root: Path) -> None:
    """A ticket that goes on with another way of paying: each part is told apart, and what is not known is no zero."""
    free = {"runtime": "hermes", "model": "nvidia/nemotron-4:free", "effort": "", "family": "nvidia"}

    def came_to(first: dict, second: dict, setting: tuple) -> tuple[dict, dict]:
        decision = {"ticket_id": "PGU-1", "role": "main", "level": 1, "guarded": False, "tried": False, "runtime": setting[0], "model": setting[1],
                    "effort": setting[2], "ways": ["plan:claude"], "decided_at": 900.0, "ended_why": "", "state": "done"}
        facts = {"settings": {"enabled": True, "one_in": 5, "pinned": []}, "mappings": {}, "decisions": [decision], "tickets": [one_ticket(first, second)],
                 "levels": {"1": {"changes": [], "state": {"plan": "default_claude_max_5x"}}}}
        report = model_outcomes.report(facts)
        return model_outcomes.outcomes(facts, plan="default_claude_max_5x")[0], report["levels"][0]["rows"][0]

    on_credits = {"runtime": "claude-sdk", "rated_usd": 2.0}
    found, row = came_to(on_credits, {"rated_usd": 3.0, "fallback": True}, ("claude-sdk", HAIKU, "high"))
    check(found["why"] == "" and near(found["usd"], 2.0) and row["credits_usd"] == "$2.00 over 1", ("the credits ran out before the rework", found, row))
    check(near(found["used"].points["claude"], 7 * .105) and near(found["used"].costs_us["claude"], 5 * .105), ("all of it used, the plan's part costs us", found))
    check("the included API credits paid for is free" in row["costs_us"] and "implementer's own part" not in row["costs_us"], row["costs_us"])
    check(near(came_to(on_credits, on_credits, ("claude-sdk", HAIKU, "high"))[0]["usd"], 4.0), "both rounds on the credits")
    unknown, row = came_to(on_credits, {"rated_usd": None, "fallback": True}, ("claude-sdk", HAIKU, "high"))
    check(unknown["used"].points is None and unknown["used"].costs_us is None and near(unknown["usd"], 2.0), ("the plan's part is not known", unknown))
    for first, second, waited, said in ((60.0, 0.0, 60.0, "1m over 1"), (None, 60.0, None, "not known (1 left out)"), (None, None, None, "not known (1 left out)"),
                                        (0.0, 0.0, 0.0, "0m over 1")):
        found, row = came_to({**free, "waited_seconds": first}, {**free, "waited_seconds": second}, ("hermes", free["model"], ""))
        check(found["waited"] == waited and row["waited"] == said, (first, second, found["waited"], row["waited"]))
    found, row = came_to({**free, "waited_seconds": 60.0}, {"rated_usd": 1.0}, ("hermes", free["model"], ""))
    check(found["waited"] == 60.0, ("the Claude round waited for nobody", found))


PARTS = {"claude": claude, "hermes": hermes, "agy": agy, "relaunch": the_relaunch, "command": the_command, "ready": readiness, "parts": what_each_part_paid}

if __name__ == "__main__":
    raise SystemExit(run("model_tries_use_test", *([PARTS[name] for name in sys.argv[1:]] or PARTS.values())))
