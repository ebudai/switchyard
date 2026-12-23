#!/usr/bin/env python3
"""SYRD-1082: who may set, read and answer what.

* Nobody but the Director may set or read a trial, over HTTP or in PostgreSQL, and the refusal is the same whether or
  not there is one. The commands are in nobody else's help.
* What is marked: a ticket given while the flag is on, one already queued when it is handed over, one by hand.
* Audit's two answers and the Director's number are required, checked before anything moves, and shown nowhere.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from review_trial_board import NAME, Board, Repo, check, fixture, run, write_cli_run  # noqa: E402
from scripts.ticket_board import review_answers, write_client  # noqa: E402


def routed(_cluster, _root: Path) -> None:
    """A board whose way back from Final Sign-Off is a plain `route`: only the one to an implementer is a return."""
    stages = [("in_progress", "implementation"), ("audit", "review"), ("director_review", "review"), ("analysis", "triage")]
    moves = [("director_review", "in_progress", "route"), ("director_review", "analysis", "route"),
             ("director_review", "done", "mark_done"), ("audit", "in_progress", "route"), ("audit", "director_review", "audit_sign_off"),
             ("audit", "done", "mark_done"), ("analysis", "in_progress", "route")]
    app = mock.Mock()
    app.workflow_configuration.return_value = {"stages": [{"name": n, "kind": k} for n, k in stages],
                                               "transitions": [{"from": f, "to": t, "action": a} for f, t, a in moves]}

    def asked(state: str, target: str, **payload) -> str:
        app.get_ticket.return_value = {"state": state}
        try:
            return str(review_answers.pop(app, "PGU-1", "route", {"target": target, **payload}, caller_role="director"))
        except ValueError as refused:
            return str(refused)

    check("say how many problems Audit missed" in asked("director_review", "in_progress"), "it is asked")
    check("'missed': 3" in asked("director_review", "in_progress", missed_problems=3), "and kept")
    for state, target in (("director_review", "analysis"), ("audit", "in_progress"), ("analysis", "in_progress")):
        check(asked(state, target) == "None", f"{state} to {target} is not a return from Final Sign-Off")
        check("this is not one" in asked(state, target, missed_problems=0), f"{state} to {target} takes no number")
    with mock.patch.object(write_client.TicketBoardWriteClient, "_ticket_action", return_value={"ticket": {}}) as sent:
        for extra, expected in (((), {}), (("--missed-problems", "0"), {"missed_problems": 0})):
            write_cli_run(["--board-url", "http://127.0.0.1:9", "--caller-role", "director", "--write-token=x", "route", "PGU-1", "--state", "in_progress", "--assignee", "app", *extra], "director")
            check(sent.call_args.args[2] == {"state": "in_progress", "assignee": "app", **expected}, sent.call_args)


def boundaries(cluster, root: Path) -> None:
    repo = Repo(root / "bounds")
    board = Board(cluster, "bounds", repo)
    try:
        board.seed("PGU-1", "PGU-2", "PGU-3", "PGU-4")
        others = ("main", "app", "ops", "audit", "inspector", "user")
        asks = ({"do": "report"}, {"do": "report", "name": NAME}, {"do": "report", "name": "no-such"}, {"do": "stop", "name": NAME},
                {"do": "start", "name": NAME, "role": "app"}, {"do": "mark", "name": NAME, "ticket": "PGU-1"}, {"do": "nonsense"}, {})
        functions = ("review_trial_facts()", f"stop_review_trial('{NAME}')", f"start_review_trial('{NAME}', 'app', '', '', false)",
                     f"mark_review_trial_ticket('PGU-1', '{NAME}', true)")
        roles = ("director", '"user"', "main", "app", "ops", "audit", "inspector", "ticket_board_service", "ticket_board_listener")
        tables = ("review_trials", "review_trial_tickets", "ticket_review_answers", "ticket_stage_periods", "ticket_measure_past",
                  "review_measure_start")

        def refusals() -> list[object]:
            found: list[object] = []
            for role in others:
                found += [board.trial(role, **ask) for ask in asks]
                found += [board.as_role_sql(role, f"SELECT ticket_board.{call};") for call in functions]
            for role in roles:
                for table in tables:
                    try:
                        found.append((role, table, fixture.psql(board.admin, f"SET ROLE {role}; SELECT * FROM ticket_board.{table};")))
                    except Exception as exc:
                        found.append((role, table, "refused" if "permission denied" in str(exc) + str(getattr(exc, "stderr", "")) else str(exc)))
            return found

        before = refusals()
        check(board.sql("SELECT count(*) FROM ticket_board.review_trials;") == "0", "a refused start made nothing")
        check("ok" in board.trial(do="start", role="app", name=NAME), "the Director starts one")
        after = refusals()
        check(before == after, "the refusal is the same whether or not a trial exists")
        check(all((a.get("refused") if isinstance(a, dict) else a[2] == "refused") for a in after), [a for a in after if a and "refused" not in str(a)])
        texts = {re.sub(r"\b(%s)\b" % "|".join(others), "ROLE", a["refused"]) for a in after if isinstance(a, dict)}
        check(all(t.count("ROLE cannot call review_trial") >= 1 and NAME not in t for t in texts), texts)

        # The commands: in the Director's help, and an unknown word to everybody else.
        for role in others:
            for argv in (["trial-start", "app", "--name", NAME], ["trial-mark", "PGU-1", "--name", NAME], ["--help"]):
                code, text = write_cli_run(argv, role)
                check((code == 0) == (argv == ["--help"]) and "trial" not in text.replace(f"'{argv[0]}'", ""), (role, argv, text[-300:]))
        code, text = write_cli_run(["--help"], "director")
        check(code == 0 and "trial-start" in text and "trial-unmark" in text, text[-600:])
        for command in ("audit-sign-off", "audit-kick-back", "audit-documentation-kick-back"):
            code, text = write_cli_run([command, "--help"], "audit")
            check(code == 0 and "--problems" in text and "--review-effort {less,normal,more}" in text and "trial" not in text.lower(), text)
            code, text = write_cli_run([command, "PGU-1", "--reason" if "kick" in command else "--text", "x"], "audit")
            check(code == 2 and "--problems" in text and "--review-effort" in text, (command, text))

        # The marks: given while on, one already queued when it is handed over, by hand, taken off, and kept after a stop.
        for ticket in ("PGU-1", "PGU-2"):  # the second waits behind the first
            board.do(ticket, "route", "director", state="in_progress", assignee="app")
        marks = lambda: board.sql("SELECT coalesce(string_agg(ticket_id, ',' ORDER BY ticket_id), '') FROM "  # noqa: E731
                                  "ticket_board.review_trial_tickets WHERE removed_at IS NULL;")
        check(marks() == "PGU-1,PGU-2", marks())
        check("ok" in board.trial(do="unmark", ticket="pgu-2", name=NAME) and marks() == "PGU-1", marks())
        board.handed("PGU-2", "app")
        check(marks() == "PGU-1", "a mark taken off by hand is not put back by the hand-over")
        check("ok" in board.trial(do="mark", ticket="PGU-2", name=NAME) and marks() == "PGU-1,PGU-2", marks())
        check("ok" in board.trial(do="stop", name=NAME) and marks() == "PGU-1,PGU-2", "the marks outlive the flag")
        board.do("PGU-3", "route", "director", state="in_progress", assignee="app")
        check(marks() == "PGU-1,PGU-2", "nothing given after the stop is marked")
        check("ok" in board.trial(do="start", role="app", name=NAME), "the same name turns it on again")
        board.handed("PGU-3", "app")
        check(marks() == "PGU-1,PGU-2,PGU-3", "a ticket that was in the queue is given when it is handed over")
        board.do("PGU-4", "route", "director", state="in_progress", assignee="main")
        check(marks() == "PGU-1,PGU-2,PGU-3", "another role's ticket is not marked")
        for payload, words in (({"do": "start", "role": "app", "name": "second"}, f"already on trial {NAME}"),
                               ({"do": "start", "role": "main", "name": NAME}, "is of app"),
                               ({"do": "start", "role": "audit", "name": "x"}, "not a role that implements"),
                               ({"do": "start", "role": "app", "name": "Two words"}, "name is 1 to 40"),
                               ({"do": "mark", "ticket": "PGU-1", "name": "nope"}, "no trial named nope"),
                               ({"do": "mark", "ticket": "PGU-99", "name": NAME}, "PGU-99 not found"),
                               ({"do": "report", "name": "nope"}, "no trial named nope"),
                               ({"do": "stop", "name": NAME, "ticket": "PGU-1"}, "own fields")):
            answer = board.trial(**payload)
            check(words in answer.get("refused", ""), (payload, answer))
        check("ok" in board.trial(do="start", role="app", name="byhand", by_hand=True), "a trial of single tickets beside the role's")

        # Autonomous mode ends at the Director's next board write, which everybody can see. A trial is not such a write.
        board.sql("INSERT INTO ticket_board.autonomous_mode_sessions (began_by, reason) VALUES ('user', 'x');")
        board.trial(do="report", name=NAME)
        board.trial(do="mark", ticket="PGU-4", name="byhand")
        check(board.sql("SELECT count(*) FROM ticket_board.autonomous_mode_sessions WHERE ended_at IS NULL;") == "1",
              "a trial does not end autonomous mode")
        board.sql("UPDATE ticket_board.autonomous_mode_sessions SET ended_at = clock_timestamp(), ended_by = 'user', end_trigger = 'manual';")

        # The verdict's answers: refused before anything moves, and every number checked.
        board.do("PGU-1", "submit_to_audit", "app", commit_hash=repo.commit("bounds", repo.main[0], {"b.txt": "b\n"}))
        good = {"text": "fine", "problems": 0, "review_effort": "normal"}
        for change, words in (({"problems": None}, "needs both review measurements"), ({"review_effort": None}, "needs both"),
                              ({"problems": -1}, "whole number from 0"), ({"problems": True}, "whole number"), ({"problems": "2"}, "whole number"),
                              ({"review_effort": "huge"}, "one of less, normal, more"), ({"missed_problems": 1}, "the Director's")):
            payload = {k: v for k, v in {**good, **change}.items() if v is not None}
            answer = board.act("PGU-1", "audit_sign_off", "audit", **payload)
            check(words in answer.get("refused", "") and board.where("PGU-1")[0] == "audit", (change, answer))
            check("trial" not in answer["refused"].lower(), answer)
        check("needs both" in board.act("PGU-1", "audit_kick_back", "audit", reason="x").get("refused", ""), "a kick-back needs them")
        check("not a verdict" in board.act("PGU-1", "defer", "director", problems=1).get("refused", ""), "nothing else takes them")
        # A verdict the board refuses records nothing: the answers are in its own transaction.
        board.act("PGU-1", "audit_sign_off", "app", **good)
        check(board.sql("SELECT count(*) FROM ticket_board.ticket_review_answers;") == "0", "a refused verdict has no answers")
        board.do("PGU-1", "audit_sign_off", "audit", **good)
        check(board.where("PGU-1")[0] == "director_review", board.where("PGU-1"))
        for payload, words in (({}, "how many problems Audit missed"), ({"missed_problems": 1.5}, "whole number")):
            answer = board.act("PGU-1", "director_kick_back", "director", reason="x", **payload)
            check(words in answer.get("refused", "") and board.where("PGU-1")[0] == "director_review", answer)
        check("not one" in board.act("PGU-3", "cancel", "director", missed_problems=1).get("refused", ""), "only a return takes it")
        board.do("PGU-1", "director_kick_back", "director", reason="x", missed_problems=2)
        document = json.dumps(board.ticket("PGU-1"))
        check("review_effort" not in document and "missed_problems" not in document, "the answers are not in the ticket")

        # A commit cache that is missing, unreadable, or without the commit never holds up a verdict: only the base stays empty.
        last = lambda: board.sql("SELECT action || ' ' || coalesce(base_commit, '-') FROM ticket_board.ticket_review_answers "  # noqa: E731
                                 "ORDER BY id DESC LIMIT 1;")
        verdict = {"reason": "one thing", "problems": 1, "review_effort": "normal"}
        other = Repo(root / "other")
        (root / "empty").mkdir()
        candidate = repo.commit("bounds", repo.main[0], {"b.txt": "b, again\n"})
        for why, caches, base in (("none", (), "-"), ("gone", (root / "gone.git",), "-"), ("no repository", (root / "empty",), "-"),
                                  ("without the commit", (other.bare,), "-"), ("the board's own", (repo.bare,), repo.main[0])):
            board.do("PGU-1", "submit_to_audit", "app", commit_hash=candidate)
            with mock.patch.object(board.app, "commit_git_dirs", caches):
                answer = board.act("PGU-1", "audit_kick_back", "audit", **verdict)
            check("ok" in answer and board.where("PGU-1")[0] == "in_progress", (why, answer))
            check(last() == f"audit_kick_back {base}", (why, last()))
    finally:
        board.close()


if __name__ == "__main__":
    raise SystemExit(run("review_trial_authority_test", routed, boundaries))
