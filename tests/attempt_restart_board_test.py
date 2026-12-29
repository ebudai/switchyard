#!/usr/bin/env python3
"""SYRD-1262 on a real board, with the real listener: an attempt that is not worth repairing is done again from main, in a
new session of a stronger model. How often a setting is tried is model_choice_test's."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import router_role_board_test as rrt  # noqa: E402
import schema_function_drift  # noqa: E402
from model_tries_board import HAIKU, OPUS, SONNET, Repo, Tries, check, fixture, home  # noqa: E402
from model_tries_board_test import read_cli_text  # noqa: E402
from review_trial_board import run, write_cli_run  # noqa: E402

MIGRATION = ROOT / "scripts/ticket_board/migrations/pgu1157_syrd1262_restart_attempt.sql"
NORMAL = {1: ("claude", HAIKU, "high"), 2: ("claude", SONNET, "high"), 3: ("claude", OPUS, "high")}
LOWER = ("claude", HAIKU, "medium")
BROKEN = "It rewrites the wrong module and none of its tests run."
AUDITS = {"reason": BROKEN, "problems": 9, "review_effort": "less"}


def restarts(board: Tries, ticket: str) -> list[dict]:
    return json.loads(board.sql("SELECT coalesce(json_agg(to_jsonb(r) ORDER BY r.number), '[]') FROM ticket_board.ticket_restarts r "
                                f"WHERE r.ticket_id = '{ticket}';"))


def sessions(board: Tries, ticket: str, role: str = "main") -> list[list]:
    return json.loads(board.sql("SELECT coalesce(json_agg(json_build_array(s.model, s.effort, s.handed_at < 'infinity') ORDER BY s.id), '[]') "
                                f"FROM ticket_board.ticket_role_sessions s WHERE s.ticket_id = '{ticket}' AND s.role = '{role}';"))


def place(board: Tries, ticket: str) -> tuple[str, str]:
    found = board.ticket(ticket)
    return found["state"], found["assignee"]


def handed_over(board: Tries, ticket: str, role: str = "main") -> str:
    """What the pane was last told of the ticket."""
    return [text for target, text in board.sent if role in target and ticket in text][-1]


def attempted(board: Tries, level: int | None, **more) -> str:
    """A ticket whose attempt has been handed in and is with Audit."""
    ticket = board.new(level, **more)
    board.start(ticket)
    board.counted(ticket, "main", usd=2.0)
    board.submit(ticket)
    board.audited(ticket)
    return ticket


def kept(board: Tries, ref: str) -> str:
    return board.repo.git(board.repo.bare, "rev-parse", ref)


def too_late(board: Tries, ticket: str, role: str = "main") -> None:
    """The Director gives the ticket out again while its implementer is still in the turn of the attempt before."""
    board.do(ticket, "route", "director", state="in_progress", assignee=role)
    commit = board.repo.commit(f"late-{ticket}", board.repo.main[0], {f"late-{ticket}.txt": "x\n"})
    answer = board.act(ticket, "submit_to_audit", role, commit_hash=commit)
    check("was given up, so nothing of it" in answer.get("refused", "") and place(board, ticket) == ("in_progress", role), (answer, place(board, ticket)))


def held(only: str = ""):
    """Every provider is on hold, or the one of this model, and each model has an allowance of its own."""
    from scripts.ticket_board import complexity_session

    stack = contextlib.ExitStack()
    stack.enter_context(mock.patch.object(complexity_session, "_out_of_quota", lambda _c, _rt, model, _b: "it is held" if only in model else ""))
    stack.enter_context(mock.patch("scripts.ticket_board.provider_fallback.provider_allowance", lambda _rt, model, _b="": model))
    return stack


def audit_restarts(cluster, root: Path) -> None:
    """Tries on: a try fails, the next session is new and on a stronger model, and the second time the Director decides."""
    board = Tries(cluster, "restart", Repo(root / "restart"))
    seat = home(root / "restart-home")
    try:
        board.draws(True)
        ticket = attempted(board, 1)
        check(board.now_on("main") == LOWER and board.decision(ticket)["tried"], ("a try", board.now_on("main")))
        old = board.ticket(ticket)["commit_hash"]
        board.sql(f"UPDATE ticket_board.ticket_role_sessions SET session_id = 'its-own' WHERE ticket_id = '{ticket}' AND role = 'main';")
        before, resumed = len(board.sent), len(board.resumed)

        for actor, asked in (("app", {"reason": BROKEN}), ("main", {"reason": BROKEN}), ("audit", {"reason": " ", "problems": 1, "review_effort": "less"}),
                             ("audit", {"reason": BROKEN}), ("audit", {**AUDITS, "setting": "opus"}),
                             ("director", AUDITS)):
            check("refused" in board.act(ticket, "restart_attempt", actor, **asked), (actor, asked))
        check(restarts(board, ticket) == [] and place(board, ticket) == ("audit", "audit"), "a refusal changes nothing")

        answer = board.do(ticket, "restart_attempt", "audit", **AUDITS)
        check(place(board, ticket) == ("in_progress", "main"), place(board, ticket))
        said = json.dumps([answer, board.get(f"/api/tickets/{ticket}").decode()[-4000:]])
        check("not worth repairing" in said and BROKEN in said, "the reason is on the ticket")
        check(not re.search(r"\btr(y|ies|ied)\b|setting|stronger", board.ticket(ticket)["comments"][-1]["text"]), "and nothing of what ran")
        rows = restarts(board, ticket)
        check([(r["by_role"], r["stage"], r["role"], r["commit_hash"], r["outcome"], r["counts"]) for r in rows]
              == [("audit", "audit", "main", old, "again", True)], rows)

        # The pane is still in the old attempt: it cannot hand that in.
        commit = board.repo.commit("late", board.repo.main[0], {"late.txt": "x\n"})
        late = board.act(ticket, "submit_to_audit", "main", commit_hash=commit)
        check("was given up, so nothing of it" in late.get("refused", ""), late)

        board.busy.clear()
        with mock.patch.dict(os.environ, {"TICKET_BOARD_COMMIT_GIT_DIR": str(board.repo.bare)}):
            board.deliver()
        check(board.now_on("main") == NORMAL[2], ("haiku had it, so the next level's normal one", board.now_on("main")))
        check(board.resumed[resumed:] == [""], ("a new session, not the old conversation", board.resumed))
        text = handed_over(board, ticket)
        ref = f"refs/switchyard/attempts/{ticket}/1"
        for part in (BROKEN, "from the current main", old, ref, "need not use any of it"):
            check(part in text, (part, text))
        check(kept(board, ref) == old, "the old commit has a ref of its own")
        check(sessions(board, ticket) == [[HAIKU, "medium", True], [SONNET, "high", True]], sessions(board, ticket))
        told = [t for t in board.told() if ticket in t and "done again" in t]
        check(len(told) == 1 and told[0].startswith("Nothing to do") and "haiku" not in told[0], told)
        check(len(board.sent) > before, "sent")

        # It counts at once, before the ticket is finished, and for the setting that failed.
        check(board.settle(seat) == 1, "the level is looked at again")
        report = board.report()
        lower = next(row for row in report["levels"][0]["rows"] if row["setting"].startswith(f"{HAIKU} medium"))
        check(lower["restarts"] == 1 and lower["share"] == 0.1 and "done again" in lower["share_why"], lower)
        check([(r["ticket"], r["from"], r["to"], r["counts"]) for r in report["restarts"]]
              == [(ticket, "claude-haiku-5-5 medium on claude", "claude-sonnet-5-6 high on claude", True)], report["restarts"])
        text = read_cli_text(board)
        check("Restarts (1)" in text and BROKEN in text and "Share of the tickets now" in text, text)
        check(board.settle(seat) == 0, "once")

        # A kick-back of the new attempt keeps its model and its conversation.
        board.submit(ticket)
        board.audited(ticket)
        board.do(ticket, "audit_kick_back", "audit", reason="fix", problems=1, review_effort="normal", needed_complexity=1)
        board.deliver()
        check(board.now_on("main") == NORMAL[2] and "Do " + ticket not in handed_over(board, ticket), handed_over(board, ticket))

        # The second time.
        board.submit(ticket)
        board.audited(ticket)
        board.do(ticket, "restart_attempt", "audit", **AUDITS)
        check(place(board, ticket) == ("analysis", "director"), ("the Director decides", place(board, ticket)))
        check([(r["outcome"], r["counts"]) for r in restarts(board, ticket)] == [("again", True), ("director", False)], restarts(board, ticket))
        asked = [t for t in board.notices() if t.startswith(f"Decide on {ticket}")]
        check(len(asked) == 1 and "second time" in asked[0] and len(asked[0]) <= 200, board.notices())
        check(not [t for t in board.notices("main") if ticket in t], "and the implementer is not asked")
        # Given out again as it is, it runs on the strongest there is, in a new session, and is not sent round again.
        # Until then the pane is still in the attempt that was given up, and cannot hand that in.
        too_late(board, ticket)
        board.do(ticket, "force_move", "director", state="analysis", assignee="director", reason="again")
        board.busy.clear()
        check(board.start(ticket) == NORMAL[3], board.now_on("main"))
        check(BROKEN in handed_over(board, ticket) and place(board, ticket) == ("in_progress", "main"), handed_over(board, ticket))
        board.finish(ticket)
        board.settle(seat)
        lower = next(row for row in board.report()["levels"][0]["rows"] if row["setting"].startswith(f"{HAIKU} medium"))
        check(lower["tickets"] == 1 and lower["ids"] == [ticket], ("what it all used counts for the setting that failed", lower))
        others = [row for row in board.report()["levels"][0]["rows"] if ticket in row["ids"]]
        check(len(others) == 1, "and for no other")
    finally:
        board.close()


def the_director_restarts(cluster, root: Path) -> None:
    """In Implementation and from the other reviews; with the tries off, where it counts for nothing but the ticket."""
    board = Tries(cluster, "director", Repo(root / "director"), scheme=False)
    seat = home(root / "director-home")
    try:
        # Nothing was handed over yet.
        ticket = board.new(2)
        check("refused" in board.act(ticket, "restart_attempt", "director", reason=BROKEN), "still in triage")
        check(board.start(ticket) == NORMAL[2], "level 2")
        head = board.repo.commit("unfinished", board.repo.main[0], {"half.txt": "x\n"})
        board.gate.role_targets.update(board.listener.role_targets)
        board.gate.state_store = SimpleNamespace(read=lambda _target: SimpleNamespace(
            state="idle", last_session_start=None, last_checkout={"head": head, "cwd": str(board.repo.bare), "at": 1.0}))
        for actor in ("audit", "main"):
            check("refused" in board.act(ticket, "restart_attempt", actor, reason=BROKEN, problems=1, review_effort="less"), actor)
        board.do(ticket, "restart_attempt", "director", reason=BROKEN)
        check(place(board, ticket) == ("in_progress", "main") and restarts(board, ticket)[0]["counts"] is False, restarts(board, ticket))
        check("refused" in board.act(ticket, "restart_attempt", "director", reason=BROKEN), "there is no new attempt yet")
        board.busy.clear()
        board.deliver()
        text = handed_over(board, ticket)
        check(board.now_on("main") == NORMAL[3] and head in text and BROKEN in text, (board.now_on("main"), text))
        check(kept(board, f"refs/switchyard/attempts/{ticket}/1") == head, "where its checkout stood")
        check(board.settle(seat) == 0 and board.sql("SELECT count(*) FROM ticket_board.model_try_tickets;") == "0", "no try, no evidence")
        check(not [t for t in board.notices() if ticket in t and "Nothing to do" in t], "the Director knows what it did")
        board.finish(ticket)

        # From Final Sign-Off, where Audit had approved it.
        final = attempted(board, 1)
        board.do(final, "audit_sign_off", "audit", text="ok", problems=0, review_effort="normal", needed_complexity=None)
        check(board.ticket(final)["audit_signoff"], "approved")
        stage = place(board, final)[0]
        board.do(final, "restart_attempt", "director", reason=BROKEN)
        now = board.ticket(final)
        check((now["state"], now["assignee"], now["audit_signoff"], now["commit_hash"]) == ("in_progress", "main", False, ""), (stage, now))
        board.busy.clear()
        board.deliver()
        check(board.now_on("main") == NORMAL[2], board.now_on("main"))

        # From Audit, where the workflow has no return of the Director's: what an earlier review approved falls as well.
        early = attempted(board, 1)
        board.sql(f"SET session_replication_role = replica; UPDATE ticket_board.tickets SET inspector_signoff = true WHERE id = '{early}';")
        check(place(board, early) == ("audit", "audit") and board.ticket(early)["inspector_signoff"], "the inspector had approved it")
        board.do(early, "restart_attempt", "director", reason=BROKEN)
        check(place(board, early) == ("in_progress", "main") and not board.ticket(early)["inspector_signoff"], board.ticket(early))

        # The strongest model had it: nothing is stronger, and the same one does not get it again.
        top = attempted(board, 3)
        before = len(board.asked)
        board.do(top, "restart_attempt", "audit", **AUDITS)
        board.busy.clear()
        board.deliver()
        check(place(board, top) == ("analysis", "director") and len(board.asked) == before, (place(board, top), board.asked[before:]))
        check(any(t.startswith(f"Decide on {top}") and "no stronger model" in t for t in board.told()), board.told()[-3:])
        too_late(board, top)
        board.deliver()
        check(board.now_on("main") == NORMAL[3], board.now_on("main"))
        board.finish(top)
        # An implementer that keeps one session: the same, and what it does once it has the ticket anew is taken in.
        single = board.new(2)
        board.gate.role_models["ops"] = OPUS
        board.start(single, "ops")
        board.do(single, "restart_attempt", "director", reason=BROKEN)
        check(place(board, single) == ("analysis", "director") and "one session" in restarts(board, single)[0]["outcome_why"], restarts(board, single))
        too_late(board, single, "ops")
        board.busy.clear()
        board.deliver()
        check(BROKEN in handed_over(board, single, "ops"), handed_over(board, single, "ops"))
        board.submit(single, "ops")
        check(place(board, single)[0] != "in_progress", place(board, single))
        # Unrated: the role's own model had it, which is the strongest.
        unrated = attempted(board, None)
        board.do(unrated, "restart_attempt", "audit", **AUDITS)
        board.busy.clear()
        board.deliver()
        check(place(board, unrated) == ("analysis", "director"), place(board, unrated))
    finally:
        board.close()


def it_waits_or_goes_to_the_director(cluster, root: Path) -> None:
    """The stronger model cannot be had now, or not at all: never the same one."""
    from scripts.ticket_board import complexity_session

    board = Tries(cluster, "waits", Repo(root / "waits"), scheme=False)
    clears = board.listener.session_clear
    read = clears.complexity_configured_lookup

    def nothing_goes_out(ticket: str, on: tuple, why: str) -> None:
        sent = len([1 for target, _t in board.sent if "main" in target])
        board.busy.clear()
        board.deliver()
        check(board.now_on("main") == on and len([1 for target, _t in board.sent if "main" in target]) == sent
              and place(board, ticket) == ("in_progress", "main"), (why, board.now_on("main"), board.sent[sent:], place(board, ticket)))

    try:
        # The role's saved model could not be read this once.
        ticket = attempted(board, 1)
        board.do(ticket, "restart_attempt", "audit", **AUDITS)
        clears.complexity_configured_lookup = lambda _role: None
        nothing_goes_out(ticket, NORMAL[1], "the saved model cannot be read")
        clears.complexity_configured_lookup = read
        board.deliver()
        check(board.now_on("main") == NORMAL[2] and f"Do {ticket} again" in handed_over(board, ticket), board.now_on("main"))
        board.submit(ticket)
        board.audited(ticket)
        # The pane runs the model that failed again, as after another ticket. A later round waits for the same reasons.
        board.runs("main", *NORMAL[1])
        board.do(ticket, "audit_kick_back", "audit", reason="fix", problems=1, review_effort="normal", needed_complexity=1)
        with held():
            nothing_goes_out(ticket, NORMAL[1], "a later round, and the provider is held")
        clears.complexity_configured_lookup = lambda _role: None
        nothing_goes_out(ticket, NORMAL[1], "a later round, and the saved model cannot be read")
        clears.complexity_configured_lookup = read
        board.deliver()
        check(board.now_on("main") == NORMAL[2] and f"Do {ticket} again" not in handed_over(board, ticket), (board.now_on("main"), handed_over(board, ticket)))
        # Its pane runs what it should: then nothing has to be read, and the next round goes out.
        board.submit(ticket)
        board.audited(ticket)
        board.do(ticket, "audit_kick_back", "audit", reason="fix", problems=1, review_effort="normal", needed_complexity=1)
        clears.complexity_configured_lookup = lambda _role: None
        before = len([1 for target, _t in board.sent if "main" in target])
        board.busy.clear()
        board.deliver()
        clears.complexity_configured_lookup = read
        check(board.now_on("main") == NORMAL[2] and len([1 for target, _t in board.sent if "main" in target]) > before, "a later round on its model")
        # Given up again, and given out again by the Director: it waits for the strongest too.
        board.submit(ticket)
        board.audited(ticket)
        board.do(ticket, "restart_attempt", "audit", **AUDITS)
        board.do(ticket, "route", "director", state="in_progress", assignee="main")
        with held():
            nothing_goes_out(ticket, NORMAL[2], "given out again, and the provider is held")
        board.deliver()
        check(board.now_on("main") == NORMAL[3], board.now_on("main"))
        board.finish(ticket)

        # The pane runs a weaker model than the one that failed: that is none for it either.
        ticket = attempted(board, 2)
        board.runs("main", *NORMAL[1])
        board.do(ticket, "restart_attempt", "audit", **AUDITS)
        with held("opus"):
            nothing_goes_out(ticket, NORMAL[1], "a weaker model than the one that failed")
        board.deliver()
        check(board.now_on("main") == NORMAL[3], board.now_on("main"))
        board.finish(ticket)

        # What it would run on cannot be told at all: that does not pass, so the Director decides.
        ticket = attempted(board, 1)
        board.do(ticket, "restart_attempt", "audit", **AUDITS)
        board.busy.clear()
        with mock.patch.object(complexity_session.tc, "resolve_for_role", side_effect=ValueError("the table is broken")):
            board.deliver()
        check(place(board, ticket) == ("analysis", "director") and board.now_on("main") == NORMAL[1], (place(board, ticket), board.now_on("main")))
        check(any(t.startswith(f"Decide on {ticket}") and "No stronger model could be chosen" in t for t in board.told()), board.told()[-3:])

        ticket = attempted(board, 1)
        board.do(ticket, "restart_attempt", "audit", **AUDITS)
        board.busy.clear()
        sent = len([1 for target, _t in board.sent if "main" in target])
        with mock.patch.object(complexity_session, "_out_of_quota", lambda *_a: "claude is held"), \
                mock.patch("scripts.ticket_board.provider_fallback.provider_allowance", lambda _rt, model, _b="": model):
            board.deliver()
        check(board.now_on("main") == NORMAL[1] and len([1 for target, _t in board.sent if "main" in target]) == sent, "nothing goes out")
        check(place(board, ticket) == ("in_progress", "main"), "and it waits")
        board.deliver()
        check(board.now_on("main") == NORMAL[2], "until the hold ends")
        board.finish(ticket)

        # Another ticket's command runs in the pane, so it cannot be relaunched: then the ticket waits too (SYRD-1247).
        ticket = attempted(board, 1)
        board.do(ticket, "restart_attempt", "audit", **AUDITS)
        clear = type(board.listener.session_clear)._clear_role_session
        with mock.patch.object(type(board.listener.session_clear), "_clear_role_session",
                               lambda self, conn, **more: clear(self, conn, **{**more, "keep_model_reason": "a command still runs"})):
            board.deliver()
        check(board.now_on("main") == NORMAL[1] and not [t for _target, t in board.sent if f"Do {ticket} again" in t], board.sent[-3:])
        board.deliver()
        check(board.now_on("main") == NORMAL[2], board.now_on("main"))
        board.finish(ticket)

        for name, answer in (("refused", {"status": "refused", "role": "main", "transient": False, "pane_killed": False, "detail": "no such model"}),):
            ticket = attempted(board, 1)
            board.do(ticket, "restart_attempt", "audit", **AUDITS)
            board.busy.clear()
            board.answer = answer
            board.deliver()
            board.answer = None
            check(place(board, ticket) == ("analysis", "director"), (name, place(board, ticket)))
            check(any(t.startswith(f"Decide on {ticket}") and "could not be started" in t for t in board.told()), board.told()[-3:])
            check(not [t for t in board.told() if ticket in t and "will run" in t], ("nobody is told that the pane goes on with it", board.told()[-3:]))
            check(not [t for target, t in board.sent[-2:] if "main" in target and BROKEN in t], "the same model is not given it")
            # In a later round of the new attempt too.
            ticket = attempted(board, 1)
            board.do(ticket, "restart_attempt", "audit", **AUDITS)
            board.busy.clear()
            board.deliver()
            board.submit(ticket)
            board.audited(ticket)
            board.runs("main", *NORMAL[1])
            board.do(ticket, "audit_kick_back", "audit", reason="fix", problems=1, review_effort="normal", needed_complexity=1)
            board.answer = answer
            board.busy.clear()
            board.deliver()
            board.answer = None
            check(place(board, ticket) == ("analysis", "director"), (name, "later", place(board, ticket), board.sent[-2:]))
            # Once the Director has decided, it goes out all the same: nobody else would give it to anyone.
            board.answer, before = answer, len(board.sent)
            board.do(ticket, "route", "director", state="in_progress", assignee="main")
            board.busy.clear()
            board.deliver()
            board.answer = None
            check(place(board, ticket) == ("in_progress", "main") and [1 for target, text in board.sent[before:] if "main" in target and ticket in text],
                  ("after the decision", place(board, ticket), board.sent[before:]))
    finally:
        board.close()


def its_implementer_has_other_work(cluster, root: Path) -> None:
    """The next ticket goes on waiting behind the one that is done again, and starts with its own model. Taken away and given
    back before it is submitted, the new attempt goes on."""
    board = Tries(cluster, "queued", Repo(root / "queued"), scheme=False)
    try:
        ticket = attempted(board, 1)
        other = board.new(1)
        board.do(other, "route", "director", state="in_progress", assignee="main")
        board.do(ticket, "restart_attempt", "audit", **AUDITS)
        board.deliver()
        check(f"Do {ticket} again from the start" in handed_over(board, ticket) and BROKEN in handed_over(board, ticket), handed_over(board, ticket))
        check([s[0] for s in sessions(board, ticket)] == [HAIKU, SONNET] and board.now_on("main") == NORMAL[2], sessions(board, ticket))
        check(not sessions(board, other), "one ticket at a time")
        board.do(ticket, "force_move", "director", state="analysis", assignee="director", reason="wait")
        board.deliver()
        check(board.now_on("main") == NORMAL[1] and sessions(board, other) == [[HAIKU, "high", True]], ("the other one now", sessions(board, other)))
        board.finish(other)
        check(board.start(ticket) == NORMAL[2], ("on the stronger model again", board.now_on("main")))
        text = handed_over(board, ticket)
        check("The new one was begun already" in text and f"Do {ticket} again" not in text and BROKEN in text, text)
        board.finish(ticket)
    finally:
        board.close()


def what_it_counts_for(cluster, root: Path) -> None:
    """The figures of a ticket that was given up before any review, and of one given up while the tries were off."""
    import psycopg
    from scripts.ticket_board import model_outcomes

    board = Tries(cluster, "counts", Repo(root / "counts"))
    try:
        # Rated anew before it was given up: what is known of the level it started on is not what failed.
        ticket = board.new(1)
        board.start(ticket)
        board.sql(f"UPDATE ticket_board.ticket_complexity SET complexity = 2 WHERE ticket_id = '{ticket}';")
        board.do(ticket, "restart_attempt", "director", reason=BROKEN)
        check(restarts(board, ticket)[0]["counts"] is False, restarts(board, ticket))
        for enabled, why in ((True, ""), (False, "it was done again at a time when that did not count")):
            ticket = board.new(1)
            board.busy.clear()
            check(board.start(ticket) == NORMAL[1] and board.decision(ticket)["level"] == 1, "it started while the tries were on")
            board.counted(ticket, "main", usd=2.0)
            board.set(enabled=enabled)
            board.do(ticket, "restart_attempt", "director", reason=BROKEN)
            check(restarts(board, ticket)[0]["counts"] is enabled, (enabled, restarts(board, ticket)))
            board.set(enabled=True)
            board.busy.clear()
            board.deliver()
            check(board.now_on("main") == NORMAL[2], board.now_on("main"))
            board.finish(ticket)
            with psycopg.connect(board.listener_url, autocommit=True) as conn:
                facts = conn.execute("SELECT ticket_board.model_try_facts()").fetchone()[0]
            one = next(o for o in model_outcomes.outcomes(facts, plan="") if o["id"] == ticket)
            check((one["setting"].model, one["rounds"], one["why"]) == (HAIKU, 2, why), ("a lost round and a good one", one))
    finally:
        board.close()


def the_command(cluster, root: Path) -> None:
    board = Tries(cluster, "command", Repo(root / "command"), scheme=False)
    try:
        ticket = attempted(board, 1)
        reason = root / "reason.txt"
        reason.write_text(BROKEN)
        base = ["--board-url", board.base, "--write-token", board.server.write_token]
        code, said = write_cli_run([*base, "--caller-role", "audit", "restart-attempt", ticket, "--reason-file", str(reason),
                                    "--problems", "4", "--review-effort", "less"], "audit")
        check(code in (0, None) and place(board, ticket) == ("in_progress", "main"), (code, said))
        check(board.sql(f"SELECT problems || ' ' || action FROM ticket_board.ticket_review_answers WHERE ticket_id = '{ticket}';")
              == "4 audit_kick_back", "measured as Audit's return")
        _code, said = write_cli_run(["restart-attempt", "--help"], "audit")
        flat = " ".join(str(said).split())
        check("not for a list of findings" in flat and "misses the point" in flat and "broken throughout" in flat, flat)
    finally:
        board.close()


def which_is_stronger(cluster, root: Path) -> None:
    """The rule itself, without a board."""
    del cluster, root
    from types import SimpleNamespace as Its

    from scripts.ticket_board import attempt_restart, complexity_session

    claude = {None: OPUS, 1: HAIKU, 2: SONNET, 3: OPUS}
    agy = {None: "gemini-4-neon-medium", 1: "gemini-4-helium-high", 2: "gemini-4-neon-low", 3: "gemini-4-neon-medium"}
    table = lambda models: lambda level: Its(model=models[level])  # noqa: E731
    for had, level, models, then in (
        ([HAIKU], 1, claude, (SONNET, True)), ([HAIKU], 2, claude, (SONNET, True)), ([SONNET], 2, claude, (OPUS, True)),
        ([SONNET], 1, claude, (OPUS, True)),  # the level's own is new to the ticket, but weaker than what failed
        ([HAIKU, SONNET], 1, claude, (OPUS, True)), ([OPUS], 3, claude, (OPUS, False)), ([OPUS], 2, claude, (OPUS, False)),
        (["claude-sonnet-5-5-high"], 2, claude, (OPUS, True)),  # agy's Sonnet is Sonnet, in another version too
        (["gemini-4-neon-high"], 2, claude, (SONNET, True)),
        (["gemini-4-neon-low"], 2, agy, ("gemini-4-neon-medium", False)),  # more effort is the same model again
        (["gemini-4-helium-low"], 1, agy, ("gemini-4-neon-low", True)),
        ([SONNET], None, claude, (OPUS, True)), ([OPUS], None, claude, (OPUS, False)),
        ([], 2, claude, (SONNET, True)),
    ):
        found, new = attempt_restart.stronger({"had": [{"model": one} for one in had]}, level, table(models))
        check((found.model, new) == then, (had, level, found.model, new))

    # A sibling's conversation is never carried on into it, not even where the pane runs the right model already.
    for plan, fresh in (({"matches": True, "restart": None}, False), ({"matches": True, "restart": {"number": 1}}, True)):
        with mock.patch.object(complexity_session, "_resolve_plan", return_value=plan):
            check(complexity_session.should_skip_continuation(None, None, "PGU-1", "main") is fresh, plan)


def upgraded(cluster, root: Path) -> None:
    """The board of the release before, upgraded: as a new one, with its tickets as they were; and its functions are those of
    schema.sql."""
    with mock.patch.object(rrt, "MIGRATION", MIGRATION):
        before = rrt.before_tree(root / "before")
    old, new = rrt.build_board(cluster, "older", before=before), rrt.build_board(cluster, "newer")
    psql = lambda text, url=old: fixture.psql(url, text).strip()  # noqa: E731
    fixture.seed_postgres_ticket(old, "PGU-1", title="at work before", state="in_progress", assignee="main")
    check(psql("SELECT to_regclass('ticket_board.ticket_restarts') IS NULL;") == "t", "the board before has none of it")
    tickets = "SELECT json_agg(t ORDER BY t.id)::text FROM ticket_board.tickets t;"
    was = psql(tickets)
    rrt.migrate(old)
    for again in schema_function_drift.migrations_from(MIGRATION):
        psql(again.read_text())
    check(psql(tickets) == was, "every ticket is as it was")
    names = "|".join(re.findall(r"CREATE OR REPLACE FUNCTION ticket_board\.(\w+)\(", MIGRATION.read_text()))
    for what in ("SELECT string_agg(format('%s %s %s %s', column_name, data_type, is_nullable, column_default), E'\n' ORDER BY column_name) "
                 "FROM information_schema.columns WHERE table_schema = 'ticket_board' AND table_name = 'ticket_restarts';",
                 "SELECT string_agg(pg_get_constraintdef(oid), E'\n' ORDER BY pg_get_constraintdef(oid)) FROM pg_constraint "
                 "WHERE conrelid = 'ticket_board.ticket_restarts'::regclass;",
                 "SELECT string_agg(pg_get_triggerdef(oid), E'\n') FROM pg_trigger WHERE tgname = 'tickets_a_ended_attempt';",
                 "SELECT coalesce(array_to_string(ARRAY(SELECT a::text FROM unnest(relacl) a ORDER BY 1), ' '), '-') FROM pg_class "
                 "WHERE oid = 'ticket_board.ticket_restarts'::regclass;",
                 "SELECT string_agg(md5(pg_get_functiondef(oid)) || proname || coalesce(array_to_string(ARRAY(SELECT a::text FROM unnest(proacl) a ORDER BY 1), ' '), '-'), "
                 f"E'\n' ORDER BY proname, oid::regprocedure::text) FROM pg_proc WHERE pronamespace = 'ticket_board'::regnamespace AND proname ~ '^({names})$';"):
        one, other = psql(what), psql(what, new)
        check(one and one == other, (what[:90], one[-900:], other[-900:]))
    schema_function_drift.assert_no_drift(*names.split("|"))


PARTS = {"audit": audit_restarts, "director": the_director_restarts, "waits": it_waits_or_goes_to_the_director,
         "queued": its_implementer_has_other_work, "counts": what_it_counts_for, "command": the_command, "rule": which_is_stronger, "upgraded": upgraded}

if __name__ == "__main__":
    raise SystemExit(run("attempt_restart_board_test", *([PARTS[name] for name in sys.argv[1:]] or PARTS.values())))
