#!/usr/bin/env python3
"""SYRD-1102 on a real board, with the real listener: what tickets start with, which limits hold, and what the finished
ones change. The rules themselves are model_choice_test's."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import router_role_board_test as rrt  # noqa: E402
import schema_function_drift  # noqa: E402
from model_tries_board import AGY, HAIKU, OPUS, SONNET, Repo, Tries, check, fixture, home  # noqa: E402
from review_trial_board import read_cli, run, write_cli_run  # noqa: E402
from scripts.ticket_board import model_choice, model_policy, model_tries, read_client  # noqa: E402

MIGRATION = ROOT / "scripts/ticket_board/migrations/pgu1110_syrd1102_model_tries.sql"
NORMAL = {1: ("claude", HAIKU, "high"), 2: ("claude", SONNET, "high"), 3: ("claude", OPUS, "high")}
LOWER = ("claude", HAIKU, "medium")
GEMINI = [{"runtime": "agy", "model": "gemini-4-neon-medium"}]


def off_is_as_before(cluster, root: Path) -> None:
    """Off until the Director says so, and then every start is the level table's."""
    board = Tries(cluster, "off", Repo(root / "off"), scheme=False)
    try:
        board.draws(True)
        board.agy_left()
        for level in (1, 2, 3):
            check(board.start(board.new(level)) == NORMAL[level], (level, board.asked))
        check(board.start(board.new(None)) == NORMAL[3], "an unrated one keeps the role's own model")
        check(board.sql("SELECT count(*) FROM ticket_board.model_try_tickets;") == "0", "and nothing is written")
        check(board.settle(root) == 0 and board.sql("SELECT count(*) FROM ticket_board.model_try_levels;") == "0", "nor decided")
        check(board.report()["settings"] == {"enabled": False, "one_in": 5, "pinned": []}, "the default")
        schema_function_drift.assert_no_drift(*re.findall(r"CREATE OR REPLACE FUNCTION ticket_board\.(\w+)\(", MIGRATION.read_text()))
    finally:
        board.close()


def what_may_be_tried(cluster, root: Path) -> None:
    board = Tries(cluster, "limits", Repo(root / "limits"))
    place = home(root / "limits-home")
    try:
        first = board.new(1)
        check(board.start(first) == NORMAL[1] and board.decision(first)["tried"] is False, "chance said no")
        board.draws(True)
        ticket = board.new(1)
        check(board.start(ticket) == LOWER and board.decision(ticket)["tried"] is True, (board.now_on("main"), board.decision(ticket)))
        # Complexity 3, and work that a mistake is dear in.
        third = board.new(3)
        check(board.start(third, "app") == NORMAL[3] and board.decision(third)["tried"] is False, "level 3 has nothing else on Claude")
        for title, reason in (("Rotate the credentials", "x"), ("Tidy up", "a migration of one table"), ("Release notes tool", "x"), ("Fix the login permission", "x")):
            careful = board.new(1, title=title, reason=reason)
            runtime, model, effort = board.start(careful, "app")
            check((model, effort) in ((HAIKU, "xhigh"), (SONNET, "low")) and board.decision(careful)["guarded"], (title, model, effort))
        plain = board.new(1, title="Name the author of a page", reason="x")
        board.start(plain, "app")
        check(not board.decision(plain)["guarded"], "the author of a page is no matter of authorization")

        # The User's Fable, an unrated ticket and a pinned level are left alone.
        fable = board.new(2)
        board.sql(f"UPDATE ticket_board.ticket_complexity SET allow_fable = true WHERE ticket_id = '{fable}';")
        check(board.start(fable, "app")[1] == "claude-fable-5-2" and not board.decision(fable), "the User's own word")
        unrated = board.new(None)
        check(board.start(unrated, "app") == NORMAL[3] and not board.decision(unrated), "unrated")
        board.set(pin=1)
        pinned = board.new(1)
        check(board.start(pinned, "app") == NORMAL[1] and not board.decision(pinned), "a pinned level")
        check(board.set(unpin=1)["ok"]["settings"]["pinned"] == [], "until it is unpinned")
        board.sql("INSERT INTO ticket_board.project_complexity_config (mappings) VALUES "
                  f"""('{{"claude": {{"2": {{"model": "{OPUS}", "effort": "low"}}}}}}') ON CONFLICT (singleton) DO UPDATE SET mappings = EXCLUDED.mappings;""")
        mapped = board.new(2)
        check(board.start(mapped, "app") == ("claude", OPUS, "low") and not board.decision(mapped), "the project's own mapping")
        check(board.report()["mapped"] == {"claude": ["2"]}, "which the report calls a pin")
        board.sql("UPDATE ticket_board.project_complexity_config SET mappings = '{}';")

        # Another CLI: signed in, with something left, and read a moment ago.
        def ways(level: int = 2, role: str = "app", **more) -> set[str]:
            """Every way of paying the next ticket could be tried on: one after the other is told to be the best."""
            found = set()
            for way, best in (("plan:claude", "claude|" + SONNET + "|high"), ("plan:agy-gemini", "agy|gemini-4-neon-low|"),
                              ("plan:agy-claude", "agy|claude-sonnet-5-5-high|")):
                others = [w for w in ("plan:claude", "plan:agy-gemini", "plan:agy-claude") if w != way]
                state = json.dumps({"best": {way: best}, "before": {}, "cheaper": [[way, other, best] for other in others]})
                board.sql(f"INSERT INTO ticket_board.model_try_levels (level, state) VALUES ({level}, '{state}') "
                          "ON CONFLICT (level) DO UPDATE SET state = EXCLUDED.state;")
                board.draws(False)
                started = board.start(board.new(level, **more), role)
                found.add({"claude": "plan:claude"}.get(started[0]) or ("plan:agy-gemini" if "gemini" in started[1] else "plan:agy-claude"))
            board.sql("DELETE FROM ticket_board.model_try_levels;")
            return found

        claude, gemini, theirs = "plan:claude", "plan:agy-gemini", "plan:agy-claude"
        check(ways() == {claude}, "nobody has read agy's allowance yet")
        board.agy_left()
        check(ways() == {claude, gemini, theirs}, "agy is ready")
        board.agy_left(gemini=0.0)
        check(ways() == {claude, theirs}, "Gemini has nothing left")
        board.agy_left(at=time.time() - 7200)
        check(ways() == {claude}, "a reading of two hours ago says nothing")
        board.agy_left()
        board.listener.agy_models_reader = lambda: []
        check(ways() == {claude}, "agy lists no models: it is not signed in")
        board.listener.agy_models_reader = lambda: list(AGY)
        with mock.patch("scripts.ticket_board.provider_fallback._target_hold", lambda _c, runtime, _m, **_k: {"held": runtime == "agy"}):
            check(ways() == {claude}, "a provider on hold")
        refused = lambda _policy, runtime, model="", **_k: "a rule" if "gemini" in model else ""  # noqa: E731
        with mock.patch.object(model_policy, "refusal", refused):
            check(gemini not in ways(), "a maker the project may not use")
    finally:
        board.close()
    del place


def complexity_3_is_earned(cluster, root: Path) -> None:
    """SYRD-1262: a model that took complexity 2 may be tried on 3, and never on a guarded ticket."""
    board = Tries(cluster, "three", Repo(root / "three"))
    try:
        board.draws(True)
        low, normal, high = (f"claude|{model}|{effort}" for model, effort in ((HAIKU, "high"), (SONNET, "high"), (OPUS, "low")))
        offers = {"plan:claude": {"normal": normal, "settings": [low, normal, high]}}

        def won(best: str | None) -> tuple[str, str, str]:
            state = json.dumps({"best": {"plan:claude": best} if best else {}, "before": {}, "cheaper": [], "offers": offers})
            board.sql(f"INSERT INTO ticket_board.model_try_levels (level, state) VALUES (2, '{state}') "
                      "ON CONFLICT (level) DO UPDATE SET state = EXCLUDED.state;")
            return board.start(board.new(3))

        # Of the model that won, as much effort as it won with, or more.
        at_two = {"2": {"best": {"plan:claude": low}, "offers": offers}}
        fit = [effort for effort in model_choice.EFFORTS if model_tries.earned_on_three(model_choice.Setting("claude", HAIKU, effort), at_two)]
        check(fit == ["high", "xhigh"], ("Haiku took complexity 2 with high", fit))
        check(won(None) == won(normal) == NORMAL[3], ("nothing has won", board.now_on("main")))
        check(won(low) == ("claude", HAIKU, "xhigh"), ("Haiku took complexity 2, and its strongest setting goes first", board.now_on("main")))
        for title in ("Rotate the credentials", "Release the tool", "Migrate a table"):
            careful = board.new(3, title=title)
            check(board.start(careful) == NORMAL[3] and board.decision(careful)["guarded"], (title, board.now_on("main")))
        board.listener.session_clear.model_try_draw = lambda: 0.21
        check(won(low) == NORMAL[3], ("all tries together, one in five", board.now_on("main")))
        board.set(enabled=False)
        board.draws(True)
        check(won(low) == NORMAL[3], "off")
    finally:
        board.close()
    free_on_three(cluster, root)


def free_on_three(cluster, root: Path) -> None:
    """A free model too: it has no rank, so it counts as below the normal setting until complexity 2 starts with it."""
    free, other = "hermes|nvidia/nemotron-4:free|", "hermes|openai/gpt-oss-2:free|"
    entries = [dict(zip(("runtime", "model"), key.split("|"))) for key in (free, other)]
    with mock.patch.object(model_policy, "refuse_introduced", lambda *_a, **_k: None):  # the User may allow a project free models
        board = Tries(cluster, "threefree", Repo(root / "threefree"), fallbacks=entries)
    try:
        board.draws(True)
        with mock.patch.object(model_policy, "refusal", lambda *_a, **_k: ""), mock.patch.object(model_tries, "ready", lambda *_a, **_k: True), \
                mock.patch("scripts.ticket_board.shared_allowance.granted", lambda *_a, **_k: True):
            for cheaper, title, starts in (
                ([], "", NORMAL[3]), ([["free", "plan:agy-gemini", free]], "", NORMAL[3]), ([["free", "plan:claude", other]], "", other),
                ([["free", "plan:claude", free]], "Rotate the credentials", NORMAL[3]), ([["free", "plan:claude", free]], "", free),
                ([["free", "plan:agy-gemini", free], ["plan:agy-gemini", "plan:claude", "agy|gemini-4-neon-low|"]], "", free),
            ):
                board.sql("DELETE FROM ticket_board.model_try_levels; INSERT INTO ticket_board.model_try_levels (level, state) VALUES "
                          f"(2, '{json.dumps({'best': {}, 'before': {}, 'cheaper': cheaper})}');")
                ticket = board.new(3, title=title)
                got = board.start(ticket)
                want = starts if isinstance(starts, tuple) else tuple(starts.split("|"))
                check(got[:2] == want[:2], (cheaper, title, got))
                board.do(ticket, "cancel", "director", reason="x")
                board.runs("main", "claude", OPUS, "high")
    finally:
        board.close()
    # A role whose own model is free: another free one after it took complexity 2 from that.
    ones = [model_choice.setting_of(key) for key in (free, other)]
    state = lambda best: {"2": {"best": {"free": best}, "offers": {"free": {"normal": free, "settings": [free, other]}}}}  # noqa: E731
    check([model_tries.free_earned_on_three(one, state(best), "free") for best in (free, other) for one in ones] == [False, False, False, True], "its own")
    check(not model_tries.free_earned_on_three(ones[1], state(other), "plan:claude"), "which says nothing about Claude")


def whose_work_is_reviewed_by_whom(cluster, root: Path) -> None:
    """Claude's work that Gemini reviews does not become Gemini's; a size limit and a role without fallbacks hold too."""
    state = json.dumps({"best": {}, "before": {}, "cheaper": [["plan:agy-gemini", "plan:claude", "agy|gemini-4-neon-low|"]]})
    for name, runtimes, fallbacks, moves in (
        ("ownfam", {"audit": "claude"}, GEMINI, True), ("revfam", {"audit": "agy", "inspector": "agy"}, GEMINI, False),
        ("small", {"audit": "claude"}, [{**GEMINI[0], "max_size": "small"}], False),
        ("without", {"audit": "claude"}, {"mode": "ranked", "exclude": ["agy-gemini"]}, False),
    ):
        board = Tries(cluster, name, Repo(root / name), runtimes=runtimes, fallbacks=fallbacks)
        try:
            if runtimes["audit"] == "agy":
                board.gate.role_models["audit"] = board.gate.role_models["inspector"] = "gemini-4-neon-high"
            board.agy_left()
            board.sql(f"INSERT INTO ticket_board.model_try_levels (level, state) VALUES (2, '{state}');")
            ticket = board.new(2)
            started = board.start(ticket)
            check((started[0] == "agy") is moves, (name, started))
            if name == "small":
                check(board.decision(ticket)["ways"] == ["plan:claude"], "too large for agy, and it is written down")
                small = board.new(2)
                board.sql(f"INSERT INTO ticket_board.ticket_sizes (ticket_id, size, reason, set_by) VALUES ('{small}', 'small', 'x', 'director');")
                check(board.start(small, "app")[0] == "agy" and board.decision(small)["ways"] == ["plan:agy-gemini", "plan:claude"], "one small enough")
        finally:
            board.close()


def one_ticket(cluster, root: Path) -> None:
    """A ticket that was sent back, raised, refused by the CLI, or moved to another one and back."""
    board = Tries(cluster, "ticket", Repo(root / "ticket"))
    try:
        board.draws(True)
        ticket = board.new(1)
        check(board.start(ticket) == LOWER, "a try below normal")
        board.submit(ticket)
        board.audited(ticket)
        board.do(ticket, "audit_kick_back", "audit", reason="fix", problems=1, review_effort="normal", needed_complexity=1)
        board.deliver()
        check(board.now_on("main") == NORMAL[1], ("sent back: at the normal setting", board.now_on("main")))
        check(board.decision(ticket)["effort"] == "medium", "what it started with stays written")
        board.submit(ticket)
        board.audited(ticket)
        board.do(ticket, "audit_kick_back", "audit", reason="hard", problems=1, review_effort="more", needed_complexity=2,
                 raise_complexity=True, raise_complexity_reason="subtle")
        board.deliver()
        check(board.now_on("main") == NORMAL[2], ("raised: the new level's normal setting", board.now_on("main")))

        higher = board.new(1, title="Release the tool")
        start = board.start(higher, "app")
        board.submit(higher, "app")
        board.audited(higher)
        board.do(higher, "audit_kick_back", "audit", reason="fix", problems=1, review_effort="normal", needed_complexity=1)
        board.deliver()
        check(board.now_on("app") == start != NORMAL[1], ("one above the normal setting stays there", start))
        board.do(higher, "cancel", "director", reason="enough")

        # The pane cannot be started with it: it goes on with the normal one, and nobody is told.
        before = board.told()
        third = board.new(1)
        answers = iter([{"status": "refused", "role": "app", "transient": False, "detail": "no such model"}])
        original = board.switch
        board.listener.session_clear.complexity_switcher = lambda **asked: next(answers, None) or original(**asked)
        board.start(third, "app")
        check(board.now_on("app") == NORMAL[1], ("the normal setting", board.now_on("app")))
        check(board.decision(third)["ended_why"] == "no such model", board.decision(third))
        check([t for t in board.told() if t not in before and "switch" in t] == [], "the Director has nothing to do")
        check("no such model" not in board.get(f"/api/tickets/{third}").decode(), "and the ticket does not say")

        # Its work still going on, the tries are switched off: the next hand-over is as if there had been none.
        going = board.new(1, title="Release another tool")
        check(board.start(going, "app") != NORMAL[1], "above the normal setting")
        board.set(enabled=False)
        board.submit(going, "app")
        board.audited(going)
        board.do(going, "audit_kick_back", "audit", reason="fix", problems=1, review_effort="normal", needed_complexity=1)
        board.deliver()
        check(board.now_on("app") == NORMAL[1], ("off in the middle of a ticket", board.now_on("app")))
        fourth = board.new(1)
        check(board.start(fourth, "ops") and not board.decision(fourth), "off")
    finally:
        board.close()


def another_cli(cluster, root: Path) -> None:
    """A ticket is started on agy, and the next one finds the role's own CLI again."""
    board = Tries(cluster, "cross", Repo(root / "cross"), fallbacks=GEMINI)
    try:
        board.agy_left()
        board.sql("INSERT INTO ticket_board.model_try_levels (level, state) VALUES "
                  "(2, '{\"best\": {}, \"before\": {}, \"cheaper\": [[\"plan:agy-gemini\", \"plan:claude\", \"agy|gemini-4-neon-low|\"]]}');")
        ticket = board.new(2)
        check(board.start(ticket) == ("agy", "gemini-4-neon-low", ""), board.now_on("main"))
        shown = board.get(f"/api/tickets/{ticket}").decode()
        check("model_try" not in shown and "tried" not in json.loads(shown).get("complexity", {}), "nothing of it on the ticket")
        board.finish(ticket, points=2.0, usd=None)
        level_1 = board.new(1)
        check(board.start(level_1) == NORMAL[1], ("back on its own CLI", board.now_on("main")))
        board.finish(level_1)
        again = board.new(2)
        board.start(again)
        check(board.now_on("main")[0] == "agy", "and there again")
        board.submit(again)
        board.audited(again)
        board.do(again, "audit_kick_back", "audit", reason="fix", problems=1, review_effort="normal", needed_complexity=2)
        board.deliver()
        check(board.now_on("main") == ("agy", "gemini-4-neon-low", ""), "sent back at that CLI's normal setting, it stays in its conversation")
        board.finish(again, points=1.0, usd=None)
        # Its pane is gone and the new one did not come up: that is for the Director, as ever.
        lost, before = board.new(2), board.told()
        board.runs("main", *NORMAL[2])
        board.answer = {"status": "failed", "role": "main", "pane_killed": True, "detail": "it did not come up"}
        board.start(lost)
        said = [text for text in board.told() if text not in before]
        check(len(said) == 1 and f"from claude / {SONNET} to agy / gemini-4-neon-low" in said[0] and "it did not come up" in said[0], said)
        board.answer = None
        check(board.decision(lost)["ended_why"] == "it did not come up", board.decision(lost))
        board.do(lost, "cancel", "director", reason="enough")
        board.runs("main", "agy", "gemini-4-neon-low", "")
        # Off, with the pane still there.
        board.set(enabled=False)
        last = board.new(2)
        check(board.start(last) == NORMAL[2], ("the pane does not stay where a ticket left it", board.now_on("main")))
        # A pane somebody else put on another CLI is theirs, as before.
        board.sql("DELETE FROM ticket_board.model_try_tickets;")
        board.finish(last)
        board.runs("main", "agy", "gemini-4-neon-low", "")
        check(board.start(board.new(2))[0] == "agy", board.now_on("main"))
    finally:
        board.close()


def used_up_on_the_way(cluster, root: Path) -> None:
    """A provider that has nothing left when the ticket comes back; a pull board; a rating that was corrected."""
    from types import SimpleNamespace
    from scripts.ticket_board import complexity_session

    board = Tries(cluster, "usedup", Repo(root / "usedup"), fallbacks=GEMINI)
    won = json.dumps({"best": {}, "before": {}, "cheaper": [["plan:agy-gemini", "plan:claude", "agy|gemini-4-neon-low|"]]})
    try:
        board.agy_left()
        board.sql(f"INSERT INTO ticket_board.model_try_levels (level, state) VALUES (2, '{won}');")

        def back(ticket: str) -> tuple[str, str, str]:
            board.submit(ticket)
            board.audited(ticket)
            board.do(ticket, "audit_kick_back", "audit", reason="fix", problems=1, review_effort="normal", needed_complexity=2)
            board.deliver()
            return board.now_on("main")

        def held(ticket: str) -> None:
            """The pane's hook names the conversation the ticket is worked on in."""
            board.sql(f"UPDATE ticket_board.ticket_role_sessions SET session_id = 'its-own' WHERE ticket_id = '{ticket}' AND role = 'main';")
            board.gate.role_targets.update(board.listener.role_targets)
            board.gate.state_store = SimpleNamespace(read=lambda _target: SimpleNamespace(state="idle", last_session_start={"session_id": "its-own"}))

        ticket = board.new(2)
        check(board.start(ticket)[0] == "agy" and board.decision(ticket)["ways"] == ["plan:agy-gemini", "plan:claude"], board.decision(ticket))
        held(ticket)
        board.agy_left(gemini=0.0)
        check(back(ticket) == NORMAL[2], ("agy is used up: the role's own CLI", board.now_on("main")))
        check(board.resumed[-1] == "", ("and none of agy's conversation", board.resumed))
        # On one CLI it is taken along.
        board.sql("DELETE FROM ticket_board.model_try_levels;")
        board.draws(True)
        same = board.new(1)
        check(board.start(same) == LOWER and board.decision(same)["ways"] == ["plan:claude"], board.decision(same))
        held(same)
        board.submit(same)
        board.audited(same)
        board.do(same, "audit_kick_back", "audit", reason="fix", problems=1, review_effort="normal", needed_complexity=1)
        board.deliver()
        check(board.now_on("main") == NORMAL[1] and board.resumed[-1] == "its-own", board.resumed)
        board.draws(False)
        board.agy_left()

        # Tickets that implementers take themselves stay on the role's own CLI.
        board.sql(f"INSERT INTO ticket_board.model_try_levels (level, state) VALUES (2, '{won}');")
        with mock.patch.object(complexity_session, "_is_pull_board", lambda _conn: True):
            pulled = board.new(2)
            check(board.start(pulled, "app")[0] == "claude" and board.decision(pulled)["ways"] == ["plan:claude"], ("a pull board", board.now_on("app")))
        check(board.start(board.new(2), "app")[0] == "agy", "and any other goes there")
        board.sql("DELETE FROM ticket_board.model_try_levels;")

        # Raised after a kick-back it was still built at the first rating; corrected before its work was handed in it was not.
        corrected = board.new(1)
        board.start(corrected)
        board.sql(f"UPDATE ticket_board.ticket_complexity SET complexity = 2 WHERE ticket_id = '{corrected}'; "
                  "INSERT INTO ticket_board.ticket_complexity_history (ticket_id, complexity, reason, actor, source) "
                  f"VALUES ('{corrected}', 2, 'more than it seemed', 'director', 'director');")
        board.finish(corrected)
        left = board.report()["levels"][0]["left_out"]
        check(left.get("its rating was corrected") == 1, left)
    finally:
        board.close()


def held_on_another_cli(cluster, root: Path) -> None:
    """A provider's hold finds the pane where a ticket started it: what the role returns to is its own configured model."""
    import psycopg
    from scripts.ticket_board import provider_fallback

    board = Tries(cluster, "heldcli", Repo(root / "heldcli"), fallbacks=[{"runtime": "claude", "model": SONNET, "effort": "high"}])
    config = root / "pgu.json"
    config.write_text(json.dumps({"roles": [{"role": "main", "model": OPUS, "effort": "high"}]}))
    try:
        board.start(board.new(2))
        board.runs("main", "agy", "gemini-4-neon-low", "")
        board.sql("INSERT INTO ticket_board.provider_quota_holds (role, runtime, generation, state, deadline, reset_at, evidence, evidence_at) "
                  "SELECT 'main', 'agy', generation, 'held', clock_timestamp() + interval '1 hour', clock_timestamp() + interval '1 hour', "
                  "'{\"runtime\": \"agy\", \"source\": \"test\", \"message\": \"out\"}', clock_timestamp() FROM ticket_board.role_runtime_assignments WHERE role = 'main';")
        board.gate.role_targets.update(board.listener.role_targets)
        started = []
        with psycopg.connect(board.listener_url, autocommit=True) as conn, \
                mock.patch.object(provider_fallback, "_start_switch", lambda _l, _c, meta, **_k: started.append(meta) or True), \
                mock.patch.object(provider_fallback, "_pane_is_safe_to_switch", lambda *_a, **_k: True), \
                mock.patch("scripts.ticket_board.complexity_session._project_config_path", lambda *_a: config):
            board.listener.refresh_workflow(conn)
            provider_fallback.run(board.listener, conn, environ={"TICKET_BOARD_PROCESS_AUTHORITY": "1", "TICKET_BOARD_PROJECT": "pgu"}, clock=lambda: 1000.0)
        check([(m["primary_runtime"], m["primary_model"]) for m in started] == [("claude", OPUS)], started)
    finally:
        board.close()


def on_a_fallback(cluster, root: Path) -> None:
    """A hold chose the provider. What is known to be best there is used, and nothing is tried."""
    board = Tries(cluster, "held", Repo(root / "held"), fallbacks=GEMINI)
    try:
        board.agy_left()
        board.draws(True)
        board.sql("INSERT INTO ticket_board.role_provider_fallbacks (role, fallback_index, primary_runtime, primary_model, from_runtime, "
                  f"fallback_runtime, fallback_model) VALUES ('main', 1, 'claude', '{OPUS}', 'claude', 'agy', 'gemini-4-neon-medium');")
        board.runs("main", "agy", "gemini-4-neon-medium", "")
        plain = board.new(2)
        first = board.start(plain)
        check(first[0] == "agy" and not board.decision(plain), ("no try", first))
        board.sql("INSERT INTO ticket_board.model_try_levels (level, state) VALUES "
                  "(2, '{\"best\": {\"plan:agy-gemini\": \"agy|gemini-4-helium-high|\"}, \"before\": {}, \"cheaper\": []}');")
        known = board.new(2)
        second = board.start(known)
        check(second == ("agy", "gemini-4-helium-high", "") != first and not board.decision(known), ("the best one there", second))
        # The role's return is told to the Director, with the notice on the implementer's own ticket.
        board.sql("SELECT ticket_board.end_role_fallback('main', 'primary_hold_cleared', true, false);", board.listener_url)
        said = [json.loads(row) for row in board.sql("SELECT json_build_object('ticket', q.ticket_id, 'owner', t.assignee, 'text', q.message) "
                "FROM ticket_board.ticket_notification_queue q JOIN ticket_board.tickets t ON t.id = q.ticket_id "
                "WHERE q.payload->>'kind' = 'provider_fallback_return';").splitlines()]
        check([(row["ticket"], row["owner"]) for row in said] == [(known, "main")] and "returned from fallback" in said[0]["text"], said)
        for _ in range(4):
            board.busy.clear()
            board.deliver()
        check([text for target, text in board.sent if "director" in target].count(said[0]["text"]) == 1, ("it is sent, and once", board.sent))
    finally:
        board.close()


def it_decides(cluster, root: Path) -> None:
    """Twenty-odd finished tickets: the cheaper setting is taken without a question, and the Director is told once."""
    board = Tries(cluster, "decides", Repo(root / "decides"))
    place = home(root / "decides-home")
    try:
        tried = []
        for number in range(22):
            board.draws(number % 2 == 1)
            ticket = board.new(1)
            started = board.start(ticket)
            check(started == (LOWER if number % 2 else NORMAL[1]), (number, started))
            board.finish(ticket, usd=(1.0 if number % 2 else 5.0) + number % 5 * 0.1)
            if number % 2:
                tried.append(ticket)
            if number == 17:
                board.settle(place)
                check(not board.report()["levels"][0]["changes"], "nine a side are too few")
        waiting = board.new(1)  # a hand-over of its own while the Director is told
        before = board.notices()
        check(board.settle(place) == 1, "one level has new tickets")
        level = board.report()["levels"][0]
        check([(c["from"], c["to"]) for c in level["changes"]] == [("|".join(NORMAL[1]), "|".join(LOWER))], level["changes"])
        told = board.notices()[len(before):]
        check(len(told) == 1 and "claude-haiku-5-5 medium on claude instead of claude-haiku-5-5 high on claude" in told[0]
              and "over 11" in told[0] and "% of a week's allowance" in told[0], told)
        check(not any(t in told[0] for t in tried) and "saved" not in told[0], ("no ticket is named", told))
        check(board.settle(place) == 0 and len(board.notices()) == len(before) + 1, "once")
        # It reaches the Director, whoever has the ticket it goes with.
        board.sql("UPDATE ticket_board.ticket_notification_queue SET ticket_id = '%s', payload = jsonb_set(payload, '{id}', '\"%s\"') "
                  "WHERE payload->>'kind' = 'model_choice';" % ((board.start(waiting, "app") and waiting,) * 2))
        check(board.sql(f"SELECT state || ' ' || assignee FROM ticket_board.tickets WHERE id = '{waiting}';") == "in_progress app", "an implementer's ticket")
        for _ in range(4):
            board.busy.clear()
            board.deliver()
        arrived = [text for target, text in board.sent if "director" in target and text == told[0]]
        check(len(arrived) == 1 and told[0] not in board.notices(), ("sent, and once", arrived))
        waiting = board.new(1)
        board.draws(False)
        check(board.start(waiting) == LOWER and board.decision(waiting)["tried"] is False, "and it is used")
        rows = {row["setting"]: row for row in level["rows"]}
        mine = rows["claude-haiku-5-5 medium on claude"]
        check(mine["now"] and mine["enough"] and mine["ids"] == tried and not mine["normal"], mine)
        check(rows["claude-haiku-5-5 high on claude"]["normal"], "what it replaced is still there")
        check(all(rows[r]["tokens"]["input"] == 2000 for r in rows if rows[r]["tickets"]), "with Audit's part in it")

        # An unknown part leaves the ticket's cost unknown, and counted as left out.
        for usd, audit in ((None, 0.5), (1.0, None)):
            ticket = board.new(1)
            board.start(ticket, "app")
            board.finish(ticket, "app", usd=usd, audit=audit)
        board.settle(place)
        text = read_cli_text(board)
        check("(2 not known and left out)" in text, text)
        check("Changed: claude-haiku-5-5 high on claude to claude-haiku-5-5 medium on claude" in text, text)
        for word in ("saves", "saving", "times cheaper", "inf", "nan"):
            check(f" {word}" not in text.lower(), (word, text))

        # A ticket that something else worked on is no evidence, and says why.
        for spoil in ("fallback", "switched", "no commit"):
            ticket = board.new(1)
            board.start(ticket)
            board.counted(ticket, "main", usd=0.01)
            if spoil == "fallback":
                board.sql("UPDATE ticket_board.ticket_role_sessions SET provider_mode = 'fallback', fallback_index = 1 "
                          f"WHERE ticket_id = '{ticket}';")
            if spoil == "switched":
                board.sql(f"UPDATE ticket_board.ticket_token_usage SET models = '[{{\"model\": \"{HAIKU}\", \"effort\": \"medium\"}}, "
                          f"{{\"model\": \"{OPUS}\", \"effort\": \"high\"}}]' WHERE ticket_id = '{ticket}';")
            if spoil == "no commit":
                board.do(ticket, "submit_to_audit_without_commit", "main", reason="nothing to commit")
            else:
                board.submit(ticket)
            board.audited(ticket)
            board.do(ticket, "audit_sign_off", "audit", text="ok", problems=0, review_effort="normal", needed_complexity=None)
            if spoil == "no commit":
                board.do(ticket, "mark_done", "director")
            else:
                board.done(ticket)
        left = board.report()["levels"][0]["left_out"]
        check(left == {"it was built on a provider fallback": 1, "it was finished without a commit": 1,
                       f"it was built with {HAIKU} medium on claude, {OPUS} high on claude": 1}, left)
    finally:
        board.close()


def a_new_version_takes_the_winners_place(cluster, root: Path) -> None:
    """A way had won with a model that the sign-in no longer lists: the Director is told what took its place, once."""
    board = Tries(cluster, "replaced", Repo(root / "replaced"))
    place = home(root / "replaced-home")
    try:
        board.agy_left()
        board.listener.agy_models_reader = lambda: [*AGY, "gemini-5-helium-high"]
        won = json.dumps({"best": {}, "before": {}, "cheaper": [["plan:agy-gemini", "plan:claude", "agy|gemini-4-helium-high|"]]})
        board.sql(f"INSERT INTO ticket_board.model_try_levels (level, state) VALUES (1, '{won}');")

        def one_more() -> str:
            ticket = board.new(1)
            board.start(ticket)
            board.finish(ticket, usd=1.0)
            before = board.notices()
            check(board.settle(place) == 1, "one level has new tickets")
            return "\n".join(board.notices()[len(before):])

        told = one_more()
        check("gemini-5-helium-high on agy took the place of gemini-4-helium-high on agy, which is not offered any more" in told
              and "claude-haiku-5-5 high on claude instead of gemini-4-helium-high on agy" in told, told)
        check(one_more() == "", "not again with the next ticket")
        for _ in range(4):
            board.busy.clear()
            board.deliver()
        arrived = [text for target, text in board.sent if "director" in target and text == told]
        check(len(arrived) == 1 and told not in board.notices(), ("sent, and once", arrived, board.notices()))
    finally:
        board.close()


def read_cli_text(board: Tries, *argv: str, role: str = "director") -> str:
    with mock.patch.dict(os.environ, {"TICKET_BOARD_WRITE_TOKEN": board.server.write_token}), \
            mock.patch.object(read_client, "DEFAULT_BOARD_URL", "http://elsewhere.invalid"), \
            mock.patch("scripts.ticket_board.write_client.DEFAULT_WRITE_TOKEN", board.server.write_token):
        return read_cli(board, "model-tries", *argv, role=role)


def only_the_director(cluster, root: Path) -> None:
    board = Tries(cluster, "who", Repo(root / "who"))
    try:
        for role in ("main", "app", "ops", "audit", "inspector", "user"):
            for payload in ({}, {"enabled": False}):
                check("cannot call model_tries" in board.set(role, **payload).get("refused", ""), (role, payload))
            for call in ("model_try_facts()", "set_model_tries(false, NULL, NULL, NULL)"):
                said = str(board.as_role_sql(role, f"SELECT ticket_board.{call};"))
                check("cannot call model_tries" in said or "permission denied" in said, (role, said))
            for told in (read_cli_text(board, role=role), write_cli_run(["model-tries", "--off"], role)[1]):
                check("invalid choice: 'model-tries'" in told, (role, told[-300:]))
        for role in ("director", '"user"', "main", "app", "ops", "audit", "ticket_board_service", "ticket_board_listener"):
            for table in ("model_try_settings", "model_try_tickets", "model_try_levels", "allowance_readings"):
                try:
                    said = fixture.psql(board.admin, f"SET ROLE {role}; SELECT * FROM ticket_board.{table};")
                except Exception as exc:
                    said = str(exc) + str(getattr(exc, "stderr", ""))
                check("permission denied" in said, (role, table, said[:200]))
        for call in ("model_try_start('PGU-1', 'main')", "record_model_try('PGU-1', 'main', 1, false, false, 'claude', 'x', '', '{}')",
                     "end_model_try('PGU-1', 'x')", "settle_allowance_points()", "model_tries_to_count()"):
            said = str(board.as_role_sql("director", f"SELECT ticket_board.{call};"))
            check("permission denied" in said, ("the listener's alone", call, said))
        for wrong in ({"one_in": 1}, {"one_in": 101}, {"pin": 4}, {"unpin": 0}, {"enabled": 1}, {"one_in": True}, {"ticket": "PGU-1"}):
            check("refused" in board.set(**wrong), wrong)
        with mock.patch.dict(os.environ, {"TICKET_BOARD_WRITE_TOKEN": board.server.write_token}), \
                mock.patch("scripts.ticket_board.write_client.DEFAULT_WRITE_TOKEN", board.server.write_token):
            code, said = write_cli_run(["--board-url", board.base, "model-tries", "--one-in", "4", "--pin", "3"], "director")
            check(code == 0 and json.loads(said)["settings"]["one_in"] == 4 and json.loads(said)["settings"]["pinned"] == [3], said)
            code, said = write_cli_run(["--board-url", board.base, "model-tries"], "director")
            check(code != 0 and "give --on" in said, said)
        text = read_cli_text(board)
        check("1 in 4" in text and "Complexity 3 (pinned)" in text and "How use is measured" in text, text)
        check(json.loads(read_cli_text(board, "--json").split("\n", 1)[1])["settings"]["one_in"] == 4, "as JSON")
    finally:
        board.close()


def upgraded(cluster, root: Path) -> None:
    """The board of the release before, upgraded: as a new one, with its tickets and counts as they were, and off."""
    with mock.patch.object(rrt, "MIGRATION", MIGRATION):
        before = rrt.before_tree(root / "before")
    old, new = rrt.build_board(cluster, "older", before=before), rrt.build_board(cluster, "newer")
    psql = lambda text, url=old: fixture.psql(url, text).strip()  # noqa: E731
    fixture.seed_postgres_ticket(old, "PGU-1", title="done before", state="done", assignee="director")
    psql("INSERT INTO ticket_board.ticket_role_sessions (ticket_id, role, runtime, model, session_id) VALUES ('PGU-1', 'main', 'claude', 'm', 'past');"
         "INSERT INTO ticket_board.ticket_token_usage (ticket_id, role, round, runtime, session_id, total_tokens) VALUES ('PGU-1', 'main', 1, 'claude', 'past', 77);")
    check(psql("SELECT to_regclass('ticket_board.model_try_tickets') IS NULL;") == "t", "the board before has none of it")
    tickets = "SELECT json_agg(t ORDER BY t.id)::text FROM ticket_board.tickets t;"
    was = psql(tickets)
    rrt.migrate(old)
    for again in schema_function_drift.migrations_from(MIGRATION):  # by hand, with what replaced its functions since
        psql(again.read_text())
    check(psql(tickets) == was, "every ticket is as it was")
    check(psql("SELECT total_tokens || ' ' || num_nulls(rated_usd, allowance_points, waited_seconds) FROM ticket_board.ticket_token_usage;") == "77 3", "not known")
    check(psql("SELECT count(*) FROM ticket_board.model_try_settings WHERE enabled;") == "0", "off")
    mine = "('model_try_settings', 'model_try_tickets', 'model_try_levels', 'allowance_readings', 'ticket_token_usage')"
    names = "|".join(re.findall(r"CREATE OR REPLACE FUNCTION ticket_board\.(\w+)\(", MIGRATION.read_text()))
    for what in (f"SELECT string_agg(format('%s.%s %s %s %s', table_name, column_name, data_type, is_nullable, column_default), E'\\n' ORDER BY table_name, column_name) "
                 f"FROM information_schema.columns WHERE table_schema = 'ticket_board' AND table_name IN {mine};",
                 "SELECT string_agg(conrelid::regclass || ' ' || pg_get_constraintdef(oid), E'\\n' ORDER BY conrelid::regclass::text, pg_get_constraintdef(oid)) "
                 f"FROM pg_constraint WHERE conrelid::regclass::text IN (SELECT 'ticket_board.' || n FROM unnest(ARRAY[{mine[1:-1]}]) n);",
                 "SELECT string_agg(relname || ' ' || coalesce(array_to_string(ARRAY(SELECT a::text FROM unnest(relacl) a ORDER BY 1), ' '), '-'), E'\\n' ORDER BY relname) "
                 f"FROM pg_class WHERE relnamespace = 'ticket_board'::regnamespace AND relname IN {mine};",
                 "SELECT string_agg(md5(pg_get_functiondef(oid)) || proname || coalesce(array_to_string(ARRAY(SELECT a::text FROM unnest(proacl) a ORDER BY 1), ' '), '-'), "
                 f"E'\\n' ORDER BY proname, oid::regprocedure::text) FROM pg_proc WHERE pronamespace = 'ticket_board'::regnamespace AND proname ~ '^({names})$';"):
        one, other = psql(what), psql(what, new)
        check(one and one == other, (what[:90], one[-900:], other[-900:]))


PARTS = {"three": complexity_3_is_earned, "off": off_is_as_before, "limits": what_may_be_tried, "family": whose_work_is_reviewed_by_whom, "ticket": one_ticket,
         "cross": another_cli, "usedup": used_up_on_the_way, "heldcli": held_on_another_cli, "fallback": on_a_fallback, "decides": it_decides, "replaced": a_new_version_takes_the_winners_place, "who": only_the_director, "upgraded": upgraded}

if __name__ == "__main__":
    raise SystemExit(run("model_tries_board_test", *([PARTS[name] for name in sys.argv[1:]] or PARTS.values())))
