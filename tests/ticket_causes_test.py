#!/usr/bin/env python3
"""SYRD-1232: the cost of repairing a break counts with the ticket that caused it.

* On a real board: the Director says, corrects and clears what caused a ticket; a circle is refused, also when two
  writes race; the ticket shows it both ways; the figures per model, the tries and the trials move with it; an unknown
  part is unknown and never zero; nobody but the Director writes it.
* A repair a test batch files says what caused it, in one record that the batch's views follow (SYRD-1231). A
  recommendation to undo a commit keeps the commit it was given for, whatever is done to the cause (SYRD-1254).
* The same on a board upgraded from before this change, whose functions, table and grants are a fresh board's, and whose
  earlier filed repairs are carried over.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import tarfile
import threading
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import schema_function_drift  # noqa: E402
from review_trial_board import Board, Repo, check, fixture, read_cli, run, write_cli_run  # noqa: E402
from router_role_board_test import build_board, migrate  # noqa: E402
from scripts.ticket_board import model_outcomes, model_results, review_comparison, ticket_causes  # noqa: E402
from scripts.ticket_board.frontend_script_detail import SCRIPT_DETAIL  # noqa: E402

MIGRATION = ROOT / "scripts/ticket_board/migrations/pgu1149_syrd1232_ticket_causes.sql"
UNDO = MIGRATION.with_name("pgu1156_syrd1254_undo_commit.sql")
RESTART = MIGRATION.with_name("pgu1157_syrd1262_restart_attempt.sql")
RATED = MIGRATION.with_name("pgu1160_syrd1253_repair_complexity.sql")
CORNERS = MIGRATION.with_name("pgu1164_syrd1277_batch_corners.sql")
OPUS, SONNET = "claude-opus-5-6", "claude-sonnet-5-6"
FUNCTIONS = ("ticket_first_cause", "repair_causes", "ticket_cause_status", "cause_writer", "set_ticket_cause",
             "model_results_facts", "model_try_facts", "file_test_batch_ticket", "tell_test_batch_result")
PLAN = "default_claude_max_5x"


class Work:
    """A board with its commit cache, and tickets taken to Done by the roles, each round with its own tokens."""

    def __init__(self, cluster, name: str, root: Path):
        self.repo = Repo(root / name)
        self.board = Board(cluster, name, self.repo)
        self.names = [f"PGU-{n}" for n in range(11, 31)]
        self.board.seed(*self.names)
        self.board.sql("INSERT INTO ticket_board.ticket_complexity (ticket_id, complexity, reason, set_by) SELECT id, 2, 'x', 'director' "
                       "FROM ticket_board.tickets; INSERT INTO ticket_board.ticket_complexity_history (ticket_id, complexity, reason, actor, "
                       "source) SELECT id, 2, 'x', 'director', 'director' FROM ticket_board.tickets;")
        self.board.sql("INSERT INTO ticket_board.listener_health (pid, connected_at, panes) VALUES (1, clock_timestamp(), "
                       "'{\"app\": {\"model\": \"claude-sonnet-5-6\"}, \"main\": {\"model\": \"claude-opus-5-6\"}}') "
                       "ON CONFLICT (singleton) DO UPDATE SET panes = EXCLUDED.panes;")

    def handed(self, ticket: str, role: str, model: str, tokens: int | None, runtime: str = "claude", cost: float | None = None) -> None:
        board = self.board
        board.sql(f"UPDATE ticket_board.role_runtime_assignments SET runtime = '{runtime}' WHERE role = '{role}';")
        board.sql(f"SELECT ticket_board.note_ticket_role_session('{ticket}', '{role}', '{runtime}', '{model}', '', NULL, NULL, 'high', 2, true);",
                  board.listener_url)
        board.sql("SELECT ticket_board.record_role_session_handed((SELECT max(id) FROM ticket_board.ticket_role_sessions "
                  f"WHERE ticket_id = '{ticket}' AND role = '{role}'), clock_timestamp(), '');", board.listener_url)
        number = board.sql(f"SELECT count(*) FROM ticket_board.ticket_role_sessions WHERE ticket_id = '{ticket}' AND role = '{role}';")
        if tokens is not None:
            board.sql(f"SELECT ticket_board.record_ticket_token_usage('{ticket}', '{role}', {number}, '', '{runtime}', '{model}', "
                      f"'high', 2, '', {tokens}, 0, 0, 0, 0, {tokens}, '', 'claude_jsonl', 3);", board.listener_url)
        if cost is not None:
            board.sql(f"SELECT ticket_board.record_ticket_token_cost('{ticket}', '{role}', {number}, {cost});", board.listener_url)

    def done(self, ticket: str, *, role: str = "app", model: str = SONNET, tokens: int | None = 1000, audit: int | None = 100,
             runtime: str = "claude", cost: float | None = None, rated: float | None = None) -> None:
        board = self.board
        if board.where(ticket) != ["in_progress", role]:  # a filed repair is already in its implementer's queue
            board.do(ticket, "route", "director", state="in_progress", assignee=role)
        self.handed(ticket, role, model, tokens, runtime, cost)
        if rated is not None:
            board.sql(f"SELECT ticket_board.record_ticket_round_use('{ticket}', '{role}', 1, {rated}, NULL);", board.listener_url)
        commit = self.repo.commit(f"{ticket}-{id(self)}", self.repo.main[0], {f"{ticket}.txt": f"{ticket}\n"})
        board.do(ticket, "submit_to_audit", role, commit_hash=commit)
        self.handed(ticket, "audit", OPUS, audit)
        if rated is not None:
            board.sql(f"SELECT ticket_board.record_ticket_round_use('{ticket}', 'audit', 1, {rated / 10}, NULL);", board.listener_url)
        board.do(ticket, "audit_sign_off", "audit", text="ok", problems=0, review_effort="normal", needed_complexity=2)
        board.do(ticket, "mark_done", "director", commit_hash=commit)

    def commit_of(self, ticket: str) -> str:
        return self.board.ticket(ticket)["commit_hash"]

    def cause(self, repair: str, cause: str | None, *, actor: str = "director", **more) -> dict:
        payload = {"clear": True} if cause is None else {"cause": cause, **more}
        return self.board.act(repair, "set_caused_by", actor, **payload)

    def said(self, repair: str, cause: str | None, **more) -> None:
        answer = self.cause(repair, cause, **more)
        check("ok" in answer, (repair, cause, answer))

    def report(self) -> dict:
        fixture.TEST_WRITE_TOKEN = self.board.server.write_token
        return fixture.post_json(self.board.base, "/api/tickets/actions/model_results", {}, caller="director")["report"]

    def figure(self, name: str, ticket: str) -> object:
        return self.report()["figures"][ticket][name]

    def spent(self, report: dict) -> int:
        """Every ticket's implementer tokens once, as the lines of the report count them."""
        return sum(t["tokens"] for t in report["figures"].values() if "counted_with" not in t)

    def line(self, model: str) -> dict:
        return {line["name"]: line for line in self.report()["lines"]}[f"{model} high on claude"]

    def facts(self) -> dict:
        return json.loads(self.board.sql("SET ROLE ticket_board_listener; SELECT ticket_board.model_try_facts()::text;").splitlines()[-1])

    def as_director(self, sql: str) -> str:
        return ("SET ROLE ticket_board_service; SELECT set_config('ticket_board.caller_role', 'director', false); " + sql)


def the_field(cluster, root: Path) -> None:
    w = Work(cluster, "field", root)
    board = w.board
    A, B, C, D, E = w.names[:5]
    try:
        w.done(A)
        w.done(B, role="main", model=OPUS, tokens=3000, audit=300)
        for ticket in (C, D, E):
            board.do(ticket, "route", "director", state="in_progress", assignee="app")

        def refused(repair: str, cause: str | None, *words: str, **more) -> None:
            answer = w.cause(repair, cause, **more)
            check(all(word in str(answer.get("refused", "")) for word in words), (repair, cause, answer))

        # Unsaid, nothing changes: no ticket says anything, and no report has a word of it.
        report = w.report()
        check(set(report["left_out"]) == {"no_session", "cancelled", "no_commit"}
              and not any({"repairs", "repaired", "repairs_in_no_line", "repair_credits"} & set(line) for line in report["lines"])
              and not any({"counted_with", "repairs", "own", "in_no_line", "spent", "on_credits"} & set(t)
                          for t in report["figures"].values()), report)
        check(not any("repairs" in group for level in board.trial(do="report")["ok"]["report"]["levels"]
                      for group in level["groups"].values()), "no repairs in the trials' table")
        check(json.loads(board.get(f"/api/tickets/{B}"))["cause"] is None, "no cause")
        check("Cause:" not in read_cli(board, "ticket", B, role="director"), "nothing is shown")
        # The commit defaults to the causing ticket's; an explicit one is kept; one the board does not know is refused.
        w.said(B, A)
        full = w.commit_of(A)
        found = json.loads(board.get(f"/api/tickets/{B}"))["cause"]
        check(found == {"caused_by": {"ticket": A, "commit": full, "set_by": "director", "first": A}}, found)
        check(json.loads(board.get(f"/api/tickets/{A}"))["cause"] == {"caused": [{"id": B, "commit": full, "state": "done"}]},
              board.get(f"/api/tickets/{A}"))
        shown = read_cli(board, "ticket", B, role="director")
        check(f"caused_by: {A} at {full[:12]} (set by director)" in shown and "first of that chain" not in shown, shown)
        check(f"caused: {B} (done)" in read_cli(board, "ticket", A, role="director"), "the other direction")
        check(f"Set caused by {A} at {full[:12]}." in shown, ("the change is on the ticket", shown))
        refused(C, D, "name the commit that broke it", D)
        w.said(C, D, commit=w.repo.main[1][:9])
        check(json.loads(board.get(f"/api/tickets/{C}"))["cause"]["caused_by"]["commit"] == w.repo.main[1], "resolved in full")
        refused(C, A, "unknown commit_hash", commit="deadbeefdeadbeef")
        refused(C, A, "commit_hash must be", commit="not-a-commit")
        refused(C, "PGU-999", "ticket not found: PGU-999")
        refused("PGU-999", A, "not found")
        refused(C, "junk", "is no ticket id")
        # A circle, direct and through a chain.
        refused(C, C, "that is a circle")
        refused(D, C, "that is a circle", commit=w.repo.main[1])
        w.said(E, C, commit=full)
        refused(D, E, "that is a circle")
        refused(C, E, "that is a circle", commit=full)
        # A chain says where it goes back to.
        check(json.loads(board.get(f"/api/tickets/{E}"))["cause"]["caused_by"]["first"] == D, "E, C, D: the first is D")
        check(f"first of that chain: {D}" in read_cli(board, "ticket", E, role="director"), "and is said")
        # Corrected, the old one is named; cleared, nothing is left, and clearing again does nothing.
        w.said(E, A, commit=w.repo.main[0])
        check(f"Set caused by {A} at {w.repo.main[0][:12]} (was {C} at {full[:12]})." in read_cli(board, "ticket", E, role="director"), "corrected")
        w.said(E, None)
        w.said(E, None)
        check(json.loads(board.get(f"/api/tickets/{E}"))["cause"] is None, "cleared")
        audit = board.sql("SELECT count(*) FROM ticket_board.ticket_field_audit WHERE field = 'caused_by' AND ticket_id = "
                          f"'{E}';")
        check(audit == "3", ("set, corrected, cleared once", audit))
        for payload in ({}, {"cause": A, "clear": True}, {"clear": True, "commit": full}, {"cause": A, "extra": 1}):
            answer = board.act(C, "set_caused_by", "director", **payload)
            check("refused" in answer, (payload, answer))

        # Only the Director, over HTTP, in PostgreSQL and by command.
        for actor in ("app", "main", "audit", "ops", "user"):
            refused(C, A, "", actor=actor)
            check("ok" not in w.cause(C, A, actor=actor), actor)
        said = board.as_role_sql("app", f"SELECT ticket_board.set_ticket_cause('{C}', '{A}', NULL);")
        check("permission denied" in str(said) or "cannot say what caused" in str(said), said)
        for role, sql in (("app", "SELECT * FROM ticket_board.ticket_causes;"), ("app", "SELECT ticket_board.repair_causes();"),
                          ("ticket_board_listener", f"SELECT ticket_board.set_ticket_cause('{C}', '{A}', NULL);"),
                          ("app", f"INSERT INTO ticket_board.ticket_causes VALUES ('{E}', '{A}', 'abc1234', 'app');")):
            try:
                found = fixture.psql(board.admin, f"SET ROLE {role}; {sql}")
            except Exception as exc:
                found = str(exc) + str(getattr(exc, "stderr", ""))
            check("permission denied" in found, (role, sql, found[:300]))
        try:
            found = fixture.psql(board.admin, "SET ROLE ticket_board_service; SELECT set_config('ticket_board.caller_role', 'app', false); "
                                              f"SELECT ticket_board.set_ticket_cause('{C}', '{A}', NULL);")
        except Exception as exc:
            found = str(exc) + str(getattr(exc, "stderr", ""))
        check("cannot say what caused a ticket" in found, found[:300])

        with mock.patch("scripts.ticket_board.write_client.DEFAULT_WRITE_TOKEN", board.server.write_token):
            code, out = write_cli_run(["--board-url", board.base, "set-caused-by", E, "--by", A, "--commit", full], "director")
            check(code == 0, (code, out))
            check(f"caused: {B} (done), {E} (in_progress)" in read_cli(board, "ticket", A, role="director"), "by command")
            code, out = write_cli_run(["--board-url", board.base, "set-caused-by", E, "--clear"], "director")
            check(code == 0 and json.loads(board.get(f"/api/tickets/{E}"))["cause"] is None, (code, out))
            code, out = write_cli_run(["--board-url", board.base, "set-caused-by", E, "--clear", "--commit", full], "director")
            check(code != 0 and "--clear takes no --commit" in out, (code, out))
            code, out = write_cli_run(["--board-url", board.base, "set-caused-by", E], "director")
            check(code != 0 and "one of the arguments --by --clear is required" in out, (code, out))
        page = board.get("/").decode()
        check("causeLines(ticket.cause)" in page and "detail-cause" in page, "the page shows it")

        # Two writes that would close a circle: the second waits for the first, and is refused.
        import psycopg

        def director_connection():
            conn = psycopg.connect(board.listener_url.replace("ticket_board_listener", "ticket_board_service"), autocommit=False)
            conn.execute("SELECT set_config('ticket_board.caller_role', 'director', false)")
            return conn

        first, second, outcome = director_connection(), director_connection(), []
        try:
            first.execute("SELECT ticket_board.set_ticket_cause(%s, %s, %s)", (C, B, full))

            def other() -> None:
                try:
                    second.execute("SELECT ticket_board.set_ticket_cause(%s, %s, %s)", (B, C, full))
                    second.commit()
                    outcome.append("ok")
                except Exception as exc:
                    outcome.append(str(exc))

            thread = threading.Thread(target=other)
            thread.start()
            thread.join(1.0)
            check(thread.is_alive() and not outcome, ("the second waits", outcome))
            first.commit()
            thread.join(30)
            check(len(outcome) == 1 and "that is a circle" in outcome[0], outcome)
        finally:
            first.close()
            second.close()

        # A ticket that goes takes its causes with it, both ways.
        board.sql(f"INSERT INTO ticket_board.ticket_causes VALUES ('{E}', '{D}', 'abc1234', 'director');")
        try:
            board.sql(f"DELETE FROM ticket_board.tickets WHERE id = '{D}';")
        except Exception as exc:
            check(False, f"a ticket that caused one can still be deleted: {exc}")
        check(board.sql(f"SELECT count(*) FROM ticket_board.ticket_causes WHERE ticket_id = '{E}' OR cause_ticket_id = '{D}';") == "0", "cascades")
    finally:
        board.close()


def the_figures(cluster, root: Path) -> None:
    w = Work(cluster, "costs", root)
    board = w.board
    O, R, R2, RR, X, P, S, T, Q = w.names[:9]
    try:
        w.done(O, tokens=1000, audit=100)
        w.done(R, role="main", model=OPUS, tokens=3000, audit=300)
        check(w.line(SONNET)["figures"]["tokens"]["value"] == 1000 and w.line(OPUS)["figures"]["tokens"]["value"] == 3000, "apart")

        w.said(R, O)
        report = w.report()
        o, r = report["figures"][O], report["figures"][R]
        check((o["tokens"], o["audit_tokens"], o.get("repairs"), (o.get("own") or {}).get("tokens")) == (4000, 400, [R], 1000), o)
        check((r["tokens"], r["audit_tokens"], r.get("counted_with")) == (3000, 300, O), ("the repair's own record stays", r))
        sonnet, opus = w.line(SONNET), w.line(OPUS)
        check((sonnet["figures"]["tokens"]["value"], sonnet["figures"]["audit_tokens"]["value"], sonnet.get("repaired")) == (4000, 400, 1), sonnet)
        check(opus["figures"]["tokens"] == {"value": None, "tickets": 0, "not_known": 0, "enough": False} and opus.get("repairs") == 1,
              ("not counted a second time, and not called unknown", opus))
        check(opus["figures"]["rounds"]["tickets"] == 1, "its quality stays its own")
        check(w.spent(report) == 4000, ("the total is 4, not 7", w.spent(report)))
        text = model_results.describe(report)
        check("cost counted with the ticket that caused each" in text and "Of these repaired later" in text, text)

        w.said(R, None)
        check((w.figure("tokens", O), w.line(OPUS)["figures"]["tokens"]["value"]) == (1000, 3000), "cleared: the figures follow")
        w.done(X, tokens=20000, audit=2000)
        w.said(R, X)
        check((w.figure("tokens", X), w.figure("tokens", O)) == (23000, 1000), "pointed at another")
        w.said(R, O)
        check((w.figure("tokens", X), w.figure("tokens", O)) == (20000, 4000), "corrected: the figures follow")

        # A second repair, and a repair of a repair: all once, with the first ticket.
        w.done(R2, tokens=5000, audit=500)
        w.done(RR, role="main", model=OPUS, tokens=7000, audit=700)
        w.said(R2, O)
        w.said(RR, R)
        report = w.report()
        o = report["figures"][O]
        check((o["tokens"], o["audit_tokens"], sorted(o.get("repairs") or [])) == (16000, 1600, sorted([R, R2, RR])), o)
        check([report["figures"][t].get("counted_with") for t in (R, R2, RR)] == [O, O, O], "each with the first")
        check(w.spent(report) == 36000, ("every token once", w.spent(report)))
        line = w.line(SONNET)
        check(line["figures"]["tokens"]["value"] == 18000 and line["figures"]["tokens"]["tickets"] == 2, ("O and X", line["figures"]["tokens"]))

        # The cause itself cannot take the cost of one of its repairs: its own goes on to the first.
        check(report["figures"][R]["tokens"] == 3000 and "repairs" not in report["figures"][R], "R keeps its own")

        # Unknown is unknown, never zero.
        board.sql(f"UPDATE ticket_board.ticket_token_usage SET total_tokens = NULL WHERE ticket_id = '{R2}' AND role = 'app';")
        o, line = w.report()["figures"][O], w.line(SONNET)
        check((o["tokens"], o["audit_tokens"]) == (None, 1600), ("only the figure with a hole", o))
        check((line["figures"]["tokens"]["value"], line["figures"]["tokens"]["not_known"]) == (20000, 1), ("left out, not zero", line))
        board.sql(f"UPDATE ticket_board.ticket_token_usage SET total_tokens = 5000 WHERE ticket_id = '{R2}' AND role = 'app';")
        check(w.figure("tokens", O) == 16000, "known again")

        # An open repair's cost is not known yet; a cancelled one adds nothing; one finished without a record is unknown.
        board.do(P, "route", "director", state="in_progress", assignee="app")
        w.said(P, O, commit=w.commit_of(O))
        check(w.figure("tokens", O) is None, "open")
        board.do(P, "cancel", "director", reason="not needed")
        check(w.figure("tokens", O) == 16000, "cancelled tickets count nowhere")
        board.sql(f"SET session_replication_role = replica; UPDATE ticket_board.tickets SET state = 'done' WHERE id = '{S}';")
        w.said(S, O, commit=w.commit_of(O))
        check(w.figure("tokens", O) is None, "finished, and nobody recorded who worked on it")
        w.said(S, None)
        check(w.figure("tokens", O) == 16000, "cleared")

        # A chain through a cancelled repair still leads to the first ticket.
        w.done(T, tokens=11, audit=1)
        w.said(T, P, commit=w.commit_of(O))
        report = w.report()
        check(report["figures"][T].get("counted_with") == O and report["figures"][O]["tokens"] == 16011, report["figures"][T])
        # A cause that is not among the figures: its repair's cost is in no line, and that is said.
        board.do(Q, "route", "director", state="in_progress", assignee="app")
        w.said(T, Q, commit=w.commit_of(O))
        report = w.report()
        check(report["figures"][T].get("counted_with") == Q and report["left_out"].get("repair_in_no_line") == 1, report["left_out"])
        check(report["figures"][O]["tokens"] == 16000, "and it left the first ticket")
        check("1 repair of a ticket that is in no block above: the cost is in none." in model_results.describe(report), model_results.describe(report))
        w.said(T, None)

        # The trials' tables: the same, for the tickets of no trial. Three have a cost of their own: O with its repairs
        # (16000, 1600), X (20000, 2000) and T (11, 1).
        base = board.trial(do="report")["ok"]["report"]
        others = base["levels"][0]["groups"]["others"]
        check(others["figures"]["implementer_tokens"] == {"median": 16000, "tickets": 3} and others.get("repairs") == 3, others)
        check(others["figures"]["audit_tokens"] == {"median": 1600, "tickets": 3}, others)
        check("A repair's tokens count with the ticket that caused it" in review_comparison.describe_baseline(base), "said")
        w.said(R2, None)
        others = board.trial(do="report")["ok"]["report"]["levels"][0]["groups"]["others"]
        check(others["figures"]["implementer_tokens"] == {"median": 8000, "tickets": 4} and others.get("repairs") == 2, ("follows", others))
    finally:
        board.close()


def mixed_payment(cluster, root: Path) -> None:
    w = Work(cluster, "mixed", root)
    board = w.board
    M, N, P = w.names[:3]
    try:
        check("ok" in board.trial(do="start", role="app", name="named", by_hand=True), "a trial of marked tickets")
        w.done(M, tokens=1000, audit=100)
        w.done(N, role="main", model=OPUS, tokens=3000, audit=300, runtime="claude-sdk", cost=3.0)
        w.done(P, tokens=5000, audit=500)
        check("ok" in board.trial(do="mark", ticket=M, name="named"), "marked")

        def named() -> dict:
            return board.trial(do="report", name="named")["ok"]["report"]["levels"][0]["groups"]["trial"]["figures"]

        check("$3.00 of 1" in model_results.describe(w.report()), "on the repairer's block before the cause is set")
        check(named()["implementer_tokens"]["median"] == 1000, named())
        w.said(N, M)
        report = w.report()
        text = model_results.describe(report)
        check(report["figures"][M]["credits_usd"] == 3.0, report["figures"][M])
        check("repair_credits" in {key for line in report["lines"] if M in line["ids"] for key in line}, report["lines"])
        check("API credits used, median" in text and "$1.50 of 2" in text and "not known (0 left out)" not in text, text)
        # A trial read by its name is charged the same: a repair from outside it adds, one of its own is not counted again.
        check((named()["implementer_tokens"]["median"], named()["audit_tokens"]["median"]) == (4000, 400), named())
        w.said(P, M)
        check("ok" in board.trial(do="mark", ticket=P, name="named"), "marked")
        figures = named()
        check(figures["implementer_tokens"] == {"median": 9000, "tickets": 1}, ("once, with M", figures))
        w.said(P, None)

        # Dollars nobody rated are unknown.
        board.sql(f"UPDATE ticket_board.ticket_token_usage SET cost_usd = NULL WHERE ticket_id = '{N}' AND role = 'main';")
        report = w.report()
        check(report["figures"][M]["credits_usd"] is None, report["figures"][M])
    finally:
        board.close()


def trials_nowhere(cluster, root: Path) -> None:
    """A trial shows its own tickets and the others at its own levels: a repair of any other ticket is in no group."""
    w = Work(cluster, "nowhere", root)
    board = w.board
    Q, O, R, P, S = w.names[:5]
    try:
        check("ok" in board.trial(do="start", role="app", name="t1", model=SONNET), "a trial")
        w.done(Q, tokens=500, audit=50)
        w.handed(O, "main", OPUS, 700)  # main worked on it too, so the trial counts it apart
        w.done(O, tokens=1000, audit=100)
        w.done(R, role="main", model=OPUS, tokens=3000, audit=300)

        def read(name: str = "t1") -> tuple[dict, str]:
            report = board.trial(do="report", **({"name": name} if name else {}))["ok"]["report"]
            return report, (review_comparison.describe if name else review_comparison.describe_baseline)(report)

        def group(report: dict, who: str, level: int = 2) -> dict:
            return next(one for one in report["levels"] if one["level"] == level)["groups"][who]

        gone = "1 repair of a ticket that is in no group above: the cost is in none."
        report, text = read()
        check("repairs_in_no_group" not in report and "in no group" not in text, ("no cause, nothing to say", text))
        check(group(report, "others")["figures"]["implementer_tokens"] == {"median": 3000, "tickets": 1}, group(report, "others"))

        w.said(R, O)
        for name in ("t1", ""):
            report, text = read(name)
            who = "others"
            check(report.get("repairs_in_no_group") == 1 and group(report, who).get("repairs_in_no_group") == 1, (name, report))
            check(group(report, who)["figures"]["implementer_tokens"] == {"median": None, "tickets": 0}, group(report, who))
            check(gone in text and "counted nowhere: 1 of " in text, (name, text))
        report, _text = read()
        check("repairs_in_no_group" not in group(report, "trial"), group(report, "trial"))
        # Of a ticket the trial shows: in its figures, and nothing is lost. Without a name that ticket is in no group.
        w.said(R, Q)
        report, text = read()
        check("repairs_in_no_group" not in report and "in no group" not in text, text)
        check(group(report, "trial")["figures"]["implementer_tokens"] == {"median": 3500, "tickets": 1}, group(report, "trial"))
        check(read("")[0].get("repairs_in_no_group") == 1, "the trial's ticket is not among those of no trial")
        # A level the trial has no ticket of is not shown by name; without a name every level is.
        w.done(P, role="main", model=OPUS, tokens=20, audit=2)
        board.sql(f"UPDATE ticket_board.ticket_complexity SET complexity = 3 WHERE ticket_id = '{P}';")
        w.said(R, P)
        check(read()[0].get("repairs_in_no_group") == 1, "level 3 is not in this trial's table")
        report, text = read("")
        check("repairs_in_no_group" not in report and group(report, "others", 3)["figures"]["implementer_tokens"]["median"] == 3020, report)
        # A finished repair of an unfinished ticket has a cost to lose; an open repair and a cancelled one have none yet.
        board.do(S, "route", "director", state="in_progress", assignee="app")
        w.said(R, S, commit=w.commit_of(Q))
        for name in ("t1", ""):
            check(read(name)[0].get("repairs_in_no_group") == 1, ("a finished repair of an unfinished ticket", name))
        w.said(R, None)
        w.said(S, O, commit=w.commit_of(O))
        for name in ("t1", ""):
            check("repairs_in_no_group" not in read(name)[0], ("an open repair has no cost to lose yet", name))
        board.do(S, "cancel", "director", reason="not needed")
        for name in ("t1", ""):
            check("repairs_in_no_group" not in read(name)[0], ("a cancelled one never", name))
    finally:
        board.close()


def among_others(cluster, root: Path) -> None:
    """A trial read by its name: a repair whose first ticket is among the others counts there, and is not called lost."""
    w = Work(cluster, "among", root)
    board = w.board
    Q, O, R = w.names[:3]
    try:
        check("ok" in board.trial(do="start", role="app", name="t1", model=SONNET), "a trial")
        w.done(Q, tokens=500, audit=50)
        w.done(O, role="main", model=OPUS, tokens=1000, audit=100)
        w.done(R, role="main", model=OPUS, tokens=3000, audit=300)
        w.said(R, O)
        report = board.trial(do="report", name="t1")["ok"]["report"]
        others = report["levels"][0]["groups"]["others"]
        check(others["figures"]["implementer_tokens"] == {"median": 4000, "tickets": 1}, others)
        check("repairs_in_no_group" not in report and "in no group" not in review_comparison.describe(report), report)
    finally:
        board.close()


def page(_cluster, _root: Path) -> None:
    """The board page's lines for a cause, with and without a commit, run in node."""
    source = SCRIPT_DETAIL[SCRIPT_DETAIL.index("    function causeLines"):SCRIPT_DETAIL.index("    function sizeReviewText")]
    for cause, lines in (
            ({"ticket": "A-1", "set_by": "detective", "first": "A-1"}, ["Caused by A-1 (set by detective)"]),
            ({"ticket": "A-1", "commit": "1234567890abcdef", "set_by": "director", "first": "A-0"},
             ["Caused by A-1 at 1234567890ab (set by director)", "First ticket of that chain: A-0"])):
        out = subprocess.run(["node", "-e", source + f"\nconsole.log(JSON.stringify(causeLines({json.dumps({'caused_by': cause})})))"],
                             capture_output=True, text=True, check=True).stdout
        check(json.loads(out) == lines, out)


def filed(cluster, root: Path) -> None:
    """A repair that a test batch files says what caused it, so its cost counts there, with one record of the cause."""
    from scripts.ticket_board import batch_testing_ops
    w = Work(cluster, "filed", root)
    board = w.board
    O, N, P = w.names[:3]
    try:
        w.done(O, tokens=1000, audit=100)
        w.done(N, tokens=500, audit=50)
        board.do(P, "route", "director", state="in_progress", assignee="main")  # it records no commit
        blamed, other = w.commit_of(O), w.commit_of(N)

        def director(sql: str) -> str:
            return board.sql(w.as_director(sql)).splitlines()[-1]

        def batch(commit: str | None) -> None:
            director(f"SELECT ticket_board.start_test_batch('{w.repo.main[0]}', NULL, NULL);")
            director("SELECT ticket_board.record_test_batch_failure(NULL, 'a_test', NULL, NULL, "
                     + (f"'{commit}'" if commit else "NULL") + ", NULL);")
            director("SELECT ticket_board.judge_test_batch_failure(NULL, 'a_test', 'product', "
                     f"'{'same' if commit else 'none'}', NULL, NULL, NULL);")

        def file(cause: str | None = None, undo: str = "") -> str:
            answer = director("SELECT ticket_board.file_test_batch_ticket(NULL, ARRAY['a_test'], 'It broke', 'How it shows.', "
                              + (f"'{cause}'" if cause else "NULL") + f", '{undo}');")
            return json.loads(answer)["ticket"]

        def of_batch() -> tuple[dict, str, str]:
            """The newest batch's record of its repair, the line's words for it, and what `batches` prints."""
            facts = json.loads(board.sql("SELECT ticket_board.test_batch_facts(b) FROM ticket_board.test_batches b ORDER BY id DESC LIMIT 1;"))
            line = board.sql("SELECT ticket_board.test_batch_repair_line((SELECT max(id) FROM ticket_board.test_batches));")
            return facts["repairs"][0], line, "\n".join(batch_testing_ops._repair_lines(facts["repairs"]))

        def told() -> str:
            """The Director's line for the newest batch, as the board words it now."""
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            number = board.sql("SELECT ticket_board.tell_test_batch_result((SELECT max(id) FROM ticket_board.test_batches));")
            return board.sql(f"SELECT message FROM ticket_board.ticket_notification_queue WHERE id = {number};")

        def result() -> str:
            director("SELECT ticket_board.finish_test_batch(NULL, 'failed', NULL, NULL);")
            return told()

        def advised(commit: str, of: str | None = None, now: str | None = "") -> None:
            """Both views name `commit` to undo: with its ticket, or as the earlier one beside what the cause names now."""
            line, shown = told(), of_batch()[2]
            what, named = commit[:12], now[:12] if now else ""
            check(f"undoing {what} is recommended" in shown and shown.count("undoing ") == 1, ("batches", shown))
            if of:
                check(f"decide whether to undo {what} of {of}, as recommended" in line and "the earlier one" not in shown, (line, shown))
                return
            said, names = (named, f"names {named} now") if now else ("names none", "names no commit now")
            check(f"decide whether to undo {what} (the earlier commit; cause now {said}), as recommended" in line, line)
            check(f"the cause {names}: the recommendation was for {what}, the earlier one" in shown, shown)

        def kept(ticket: str) -> str:
            return board.sql("SELECT coalesce(cause_ticket_id, '-') || ' ' || coalesce(cause_commit, '-') FROM "
                             f"ticket_board.test_batch_repairs WHERE ticket_id = '{ticket}';")

        def status(ticket: str) -> dict:
            return json.loads(board.get(f"/api/tickets/{ticket}"))["cause"]

        def tokens() -> tuple:
            figures = w.report()["figures"]
            return figures[O]["tokens"], figures[N]["tokens"]

        batch(blamed)
        R = file(undo="every install is broken")
        check(status(R) == {"caused_by": {"ticket": O, "commit": blamed, "set_by": "director", "first": O}}, status(R))
        check(f"At filing the batch traced it to {O}, commit {blamed}. `Caused by` on this ticket is the record."
              in json.loads(board.get(f"/api/tickets/{R}"))["body"], json.loads(board.get(f"/api/tickets/{R}"))["body"])
        audit = board.sql(f"SELECT actor || '|' || reason FROM ticket_board.ticket_field_audit WHERE field = 'caused_by' AND ticket_id = '{R}';")
        check(audit.startswith("director|Filed by test batch "), audit)
        # From the filed repair to the figures.
        w.done(R, tokens=3000, audit=300)
        check(tokens() == (4000, 500), ("the repair's cost counts with what caused it", tokens()))

        # One record: corrected and then cleared, the batch's views follow. The commit to undo stays the one judged.
        check(f"decide whether to undo {blamed[:12]} of {O}, as recommended" in result(), told())
        advised(blamed, O)
        w.said(R, N)
        repair, line, text = of_batch()
        check((repair["cause"], repair["commit"]) == (N, other) and line.endswith(f"from {N})"), (repair, line))
        check(f"caused by {N} at {other[:12]}" in text and O not in text, text)
        advised(blamed, now=other)
        check(tokens() == (1000, 3500), tokens())
        w.said(R, None)
        repair, line, text = of_batch()
        check((repair["cause"], repair["commit"]) == (None, None) and "from" not in line, (repair, line))
        check("-- no known cause" in text, text)
        advised(blamed, now=None)
        check(tokens() == (1000, 500) and status(R) is None, tokens())
        w.said(R, O)  # set back
        advised(blamed, O)
        w.said(R, None)
        batch(blamed)
        later = file(undo="still broken")
        said = result()
        check(f"decide whether to undo {blamed[:12]} of {O}" in said, said)
        advised(blamed, O)

        # A judged commit no ticket records, with a cause named by hand: filing records that commit, not the one the cause's
        # ticket records, and it stays the one to undo when a cause is then said without one.
        stray = w.repo.commit("stray", w.repo.main[0], {"stray.txt": "x\n"})
        first_batch = kept(later)
        batch(stray)
        hand = file(O, undo="bad")
        check(status(hand)["caused_by"] == {"ticket": O, "commit": stray, "set_by": "director", "first": O}, status(hand))
        result()
        advised(stray, O)
        w.said(hand, N)
        advised(stray, now=other)
        # A correction changes its own repair's record and no other batch's.
        check(kept(later) == first_batch == f"{O} {blamed}" and kept(hand) == f"{N} {other}", (kept(later), kept(hand)))
        w.said(hand, O)
        advised(stray, now=blamed)
        w.said(hand, None)
        check(kept(later) == first_batch and kept(hand) == "- -", (kept(later), kept(hand)))
        # The same commit, written short on either side, is the same commit.
        director(f"SELECT ticket_board.set_ticket_cause('{hand}', '{O}', '{stray[:9]}');")
        advised(stray, O)
        batch(blamed[:9])
        short = file(undo="bad")
        w.said(short, O)
        result()
        check(kept(short) == f"{O} {blamed}", kept(short))
        advised(blamed[:9], O)

        # No commit judged: the cause's own, and where it records none the cause stands without one.
        batch(None)
        named = file(N)
        check(status(named)["caused_by"] == {"ticket": N, "commit": other, "set_by": "director", "first": N}, status(named))
        check(f"At filing the batch traced it to {N}. `Caused by`" in json.loads(board.get(f"/api/tickets/{named}"))["body"], "no commit judged")
        check(of_batch()[0]["commit"] == other, of_batch()[0])
        batch(None)
        bare = file(P)
        check(status(bare) == {"caused_by": {"ticket": P, "set_by": "director", "first": P}}, ("no commit anywhere", status(bare)))
        check(status(P) == {"caused": [{"id": bare, "state": board.where(bare)[0]}]}, status(P))
        check(f"caused_by: {P} (set by director)" in read_cli(board, "ticket", bare, role="director"), "shown without a commit")
        check(f"caused by {P}" in of_batch()[2] and " at " not in of_batch()[2].split("caused by")[1], of_batch()[2])
        w.said(bare, N)
        check(f"Set caused by {N} at {other[:12]} (was {P})." in read_cli(board, "ticket", bare, role="director"), "corrected from no commit")
        batch(None)
        check(status(file()) is None, "a batch that traced it to nothing names nothing")

        # Filing while a cause is being changed waits for it, and neither waits on the other (the change holds its lock first).
        import psycopg
        batch(blamed)
        answers: list = []
        change = psycopg.connect(board.admin, autocommit=False)
        try:
            change.execute("LOCK TABLE ticket_board.ticket_causes IN SHARE ROW EXCLUSIVE MODE")

            def other_side() -> None:
                try:
                    answers.append(file())
                except Exception as exc:
                    answers.append(exc)

            thread = threading.Thread(target=other_side)
            thread.start()
            thread.join(2.0)
            check(thread.is_alive() and not answers, ("the filing waits for the change", answers))
            try:
                change.execute("SET LOCAL ROLE ticket_board_service")
                change.execute("SELECT set_config('ticket_board.caller_role', 'director', true)")
                change.execute("SELECT ticket_board.set_ticket_cause(%s, %s, %s)", (bare, O, blamed))
                change.commit()
            except Exception as exc:
                change.rollback()
                check(False, f"the change waits on the filing: {exc}")
            thread.join(30)
            check(len(answers) == 1 and isinstance(answers[0], str) and answers[0].startswith("PGU-"), answers)
        finally:
            change.close()
    finally:
        board.close()


def the_tries(cluster, root: Path) -> None:
    w = Work(cluster, "tries", root)
    board = w.board
    O, R, Q, U = w.names[:4]
    try:
        board.sql("INSERT INTO ticket_board.model_try_settings (singleton, enabled) VALUES (true, true) "
                  "ON CONFLICT (singleton) DO UPDATE SET enabled = true;")
        for ticket in (O, U):
            board.sql(f"SELECT ticket_board.record_model_try('{ticket}', 'app', 2, false, false, 'claude', '{SONNET}', 'high', "
                      "ARRAY['plan:claude']);", board.listener_url)
        w.done(O, tokens=1000, audit=100, rated=2.0)
        w.done(R, role="main", model=OPUS, tokens=3000, audit=300, rated=6.0)  # the repair was no try
        w.done(U, tokens=2000, audit=200, rated=4.0)

        def told(facts: dict) -> dict:
            return {t["id"]: t for t in model_outcomes.outcomes(facts, plan=PLAN)}

        points = lambda usd: usd * 0.105  # noqa: E731
        alone = told(w.facts())
        check(round(sum(alone[O]["used"].points.values()), 6) == round(points(2.0 + 0.2), 6), alone[O]["used"])
        w.said(R, O)
        facts = w.facts()
        check([t["id"] for t in facts.get("repairs")] == [R] and facts["causes"] == [{"id": R, "first": O, "state": "done"}], facts["causes"])
        found = told(facts)
        check(round(sum(found[O]["used"].points.values()), 6) == round(points(2.2 + 6.6), 6), found[O]["used"])
        check(sum(found[O]["used"].tokens.values()) == 1000 + 100 + 3000 + 300 and found[O]["requests"] == 12, (found[O]["used"], found[O]["requests"]))
        check(found[O]["kinds"]["input"] == 4400 and found[O].get("repairs") == [R], found[O]["kinds"])
        check(found[U]["used"] == alone[U]["used"], "another ticket does not change")
        report = model_outcomes.report(facts)
        level = next(one for one in report["levels"] if one["level"] == 2)
        row, = level["rows"]
        check(row["tickets"] == 2 and row.get("repaired") == 1 and "repairs" not in row, row)
        check(f"{points((2.2 + 6.6 + 4.4) / 2):.2f}% of a week's allowance over 2" in row["use"], row["use"])
        check("Repaired later, repairs included" in model_outcomes.describe(report), model_outcomes.describe(report))

        # A repair that was itself a try is quality evidence for its setting, and in no cost figure.
        board.sql(f"UPDATE ticket_board.model_try_tickets SET ticket_id = '{R}', role = 'main', model = '{OPUS}' WHERE ticket_id = '{U}';")
        facts = w.facts()
        found = told(facts)
        check(found[R].get("counted_with") == O and found[R]["used"] == model_outcomes.model_cost.UNKNOWN, found[R])
        report = model_outcomes.report(facts)
        level = next(one for one in report["levels"] if one["level"] == 2)
        mine = next(one for one in level["rows"] if "opus" in one["setting"])
        check(mine.get("repairs") == 1 and mine["use"] == ticket_causes.NONE_HERE and mine["requests"] == ticket_causes.NONE_HERE, mine)
        check("Repairs, counted with their cause" in model_outcomes.describe(report), "said")

        # Where a repair's record is not whole, the ticket's cost is not known.
        board.sql(f"UPDATE ticket_board.ticket_token_usage SET rated_usd = NULL WHERE ticket_id = '{R}' AND role = 'main';")
        found = told(w.facts())
        check(found[O]["used"].points is None and found[O]["used"].tokens is not None, found[O]["used"])
        # An open repair: what it will cost is not known, so neither is the ticket's.
        board.sql(f"UPDATE ticket_board.ticket_token_usage SET rated_usd = 6.0 WHERE ticket_id = '{R}' AND role = 'main';")
        board.do(Q, "route", "director", state="in_progress", assignee="app")
        w.said(Q, O, commit=w.commit_of(O))
        found = told(w.facts())
        check(found[O]["used"] == model_outcomes.model_cost.UNKNOWN and found[O]["requests"] is None, ("an open repair", found[O]["used"]))
    finally:
        board.close()


def made_up(_cluster, _root: Path) -> None:
    """The rules a board cannot easily show, on facts as the database gives them."""
    from model_results_test import OPUS as AUDITOR, fact, results, round_

    repaired = ticket_causes.repairs([{"id": "B", "first": "A", "state": "done"}, {"id": "C", "first": "A", "state": "cancelled"},
                                      {"id": "D", "first": "A", "state": "in_progress"}])
    check(repaired.counted_with == {"B": "A", "C": "A", "D": "A"} and repaired.of == {"A": [("B", "done"), ("D", "in_progress")]}, repaired)
    check((ticket_causes.total([1, 2]), ticket_causes.total([1, None]), ticket_causes.total([])) == (3, None, 0), "a part is not the whole")

    def trial_tokens(audit: int | None, reviews: list, past: object = None) -> tuple:
        return review_comparison._own_tokens({"implementer_tokens": 5, "audit_tokens": audit, "reviews": reviews, "past": past})

    check(trial_tokens(None, []) == (5, 0), "a repair Audit never looked at used none of Audit's tokens")
    check(trial_tokens(None, [{}]) == (5, None) and trial_tokens(None, [], {"audit": 1}) == (5, None), "one it did look at is not known")
    check(review_comparison._own_tokens(None) == (None, None), "a repair that is not there is not known")

    def charged(original: dict, repair: dict, state: str = "done") -> dict:
        tickets = [{"id": name, "past": None, "reviews": [], **more} for name, more in (("A", original), ("B", repair))]
        return review_comparison._charged({"tickets": tickets, "causes": [{"id": "B", "first": "A", "state": state}]})[0]

    one = charged({"implementer_tokens": 5, "audit_tokens": 1}, {"implementer_tokens": 7, "audit_tokens": 2}, "in_progress")
    check((one["implementer_tokens"], one["audit_tokens"]) == (None, None), ("an open repair's tokens so far are not its cost", one))

    unreviewed = {"implementer_tokens": 5, "audit_tokens": None}
    one = charged(unreviewed, {"implementer_tokens": 7, "audit_tokens": 2, "reviews": [{}]})
    check((one["implementer_tokens"], one["audit_tokens"]) == (12, 2), ("a reviewed repair of a ticket nobody reviewed", one))
    one = charged(unreviewed, dict(unreviewed))
    check((one["implementer_tokens"], one["audit_tokens"]) == (10, None), ("neither reviewed: the trials say nothing of Audit", one))

    def pair(cost: float | None = None, *, b_runtime: str = "claude", b_more: dict | None = None, a_runtime: str = "claude-sdk",
             reviewed: bool = True) -> dict:
        a = fact(1, round_(runtime=a_runtime, cost_usd=1.0 if a_runtime == "claude-sdk" else None))
        b = fact(2, round_(runtime=b_runtime, cost_usd=cost, **(b_more or {})), looks=1 if reviewed else 0, auditor=AUDITOR)
        if not reviewed:
            b = {**b, "rounds": b["rounds"][:1], "stays": [b["stays"][0]] if b["stays"] else []}
        report = model_results.report({"tickets": [a, b], "finished": 2, "cancelled": 0,
                                       "causes": [{"id": "PGU-2", "first": "PGU-1", "state": "done"}]})
        return report["figures"]["PGU-1"]

    check(pair()["credits_usd"] == 1.0, "a repair on a plan spends no credits")
    check(pair(0.5, b_runtime="claude-sdk")["credits_usd"] == 1.5, "a repair on the credits adds them")
    check(pair(None, b_runtime="claude-sdk")["credits_usd"] is None, "one not rated leaves the sum unknown")
    never = pair(reviewed=False)
    check(never["audit_tokens"] == 100 and never["tokens"] == 200, ("nobody reviewed the repair: Audit used none on it", never))
    check(pair(b_more={"tokens": None})["tokens"] is None, "an uncounted repair")
    check(pair(b_more={"at": 500.0})["tokens"] is None, "a repair whose first work was not recorded is not whole")
    # Two repairs of one ticket, one of them a repair of a repair, are counted once and never twice.
    a, b, c = fact(1), fact(2), fact(3)
    report = model_results.report({"tickets": [a, b, c], "finished": 3, "cancelled": 0, "causes": [
        {"id": "PGU-2", "first": "PGU-1", "state": "done"}, {"id": "PGU-3", "first": "PGU-1", "state": "done"}]})
    check(report["figures"]["PGU-1"]["tokens"] == 300 and results(a, b, c)["figures"]["PGU-1"]["tokens"] == 100, report["figures"])
    # A repair of a ticket finished without a commit still carries its cost there.
    report = model_results.report({"tickets": [fact(1), fact(2, commit=False)], "finished": 2, "cancelled": 0,
                                   "causes": [{"id": "PGU-2", "first": "PGU-1", "state": "done"}]})
    check(report["figures"]["PGU-1"]["tokens"] == 200, "a repair without a commit cost what it cost")


def made_up_results(_cluster, _root: Path) -> None:
    """model-results where the two tickets were paid differently, where no block takes a cost, and each sum of a block."""
    from model_results_test import OPUS as AUDITOR, fact, round_

    def told(*tickets: dict, repairs: tuple = ((2, 1),)) -> tuple[dict, str, dict]:
        report = model_results.report({"tickets": list(tickets), "finished": len(tickets), "cancelled": 0,
                                       "causes": [{"id": f"PGU-{r}", "first": f"PGU-{f}", "state": "done"} for r, f in repairs]})
        lines = {line["name"].split()[0] + " " + line["cli"]: line for line in report["lines"]}
        return report, model_results.describe(report), lines

    def on(number: int, model: str = SONNET, runtime: str = "claude", cost: float | None = None, **more) -> dict:
        return fact(number, round_("app", model, runtime=runtime, cost_usd=cost), **more)  # the role the stays name

    def credits(line: dict) -> dict:
        return line["figures"]["credits_usd"]

    # The original on a plan, its repair on the credits: the dollars count with the original, and its block says so.
    report, text, lines = told(on(1), on(2, OPUS, "claude-sdk", 3.0))
    mine, theirs = lines[f"{SONNET} claude"], lines[f"{OPUS} claude-sdk"]
    check(report["figures"]["PGU-1"]["credits_usd"] == 3.0, report["figures"]["PGU-1"])
    check((credits(mine)["value"], credits(mine)["tickets"], mine.get("repair_credits")) == (3.0, 1, True), mine)
    check("$3.00 of 1" in text, text)
    # A block that holds only repairs: nothing there is unknown.
    check((credits(theirs)["tickets"], theirs["figures"]["audit_tokens"]["tickets"], theirs["figures"]["tokens"]["tickets"]) == (0, 0, 0),
          ("no sum counts a repair again", theirs["figures"]))
    check(text.count(ticket_causes.NONE_HERE) == 3 and "not known (0 left out)" not in text, text)
    # Beside tickets that used none, which is $0 and not unknown.
    _report, text, lines = told(on(1), on(2, OPUS, "claude-sdk", 3.0), on(3))
    check((credits(lines[f"{SONNET} claude"])["value"], credits(lines[f"{SONNET} claude"])["tickets"],
           credits(lines[f"{SONNET} claude"])["not_known"]) == (1.5, 2, 0), lines[f"{SONNET} claude"]["figures"])
    # Nothing spent on the credits: a plan's block says no dollars, as before.
    report, text, lines = told(on(1), on(2, OPUS))
    check(report["figures"]["PGU-1"]["credits_usd"] is None and "repair_credits" not in lines[f"{SONNET} claude"]
          and "API credits used" not in text, text)
    # The repair's dollars not rated: unknown, and said, not left off the block.
    report, text, lines = told(on(1), on(2, OPUS, "claude-sdk", None), on(3))
    block = lines[f"{SONNET} claude"]
    check(report["figures"]["PGU-1"]["credits_usd"] is None, report["figures"]["PGU-1"])
    check((credits(block)["value"], credits(block)["tickets"], credits(block)["not_known"]) == (0, 1, 1) and "API credits used" in text, block)
    # The original on the credits, its repair on a plan and on the credits.
    check(told(on(1, runtime="claude-sdk", cost=1.0), on(2, OPUS))[0]["figures"]["PGU-1"]["credits_usd"] == 1.0, "a plan adds none")
    check(told(on(1, runtime="claude-sdk", cost=1.0), on(2, OPUS, "claude-sdk", 3.0))[0]["figures"]["PGU-1"]["credits_usd"] == 4.0, "both")

    # A ticket nobody reviewed used none of Audit's tokens: a reviewed repair's still count with it.
    unreviewed = {**on(1), "rounds": [round_()], "answers": [],
                  "stays": [{"kind": "implementation", "role": "app", "handed": 10.0, "left": 20.0, "to": "final"}]}
    report = told(unreviewed, on(2, OPUS))[0]
    check(report["figures"]["PGU-1"]["audit_tokens"] == 100, report["figures"]["PGU-1"])
    check(told(unreviewed, {**unreviewed, "id": "PGU-2"})[0]["figures"]["PGU-1"]["audit_tokens"] is None, "nobody reviewed either")
    # A record that is not whole says nothing of what was used, so it stays unknown.
    lost_record = {**unreviewed, "measured": False, "history": None}
    check(told(lost_record, on(2, OPUS))[0]["figures"]["PGU-1"]["audit_tokens"] is None, "not known whether Audit looked")

    # The cause built by several models, or by one that is not known: its repair's cost is in no block, and that is said.
    for first in (fact(1, round_(), round_(model=OPUS)), fact(1, round_(model="", counted_model="", calls=None))):
        report, text, lines = told(first, on(2, OPUS))
        check(report["left_out"].get("repair_in_no_line") == 1 and report["figures"]["PGU-2"].get("in_no_line") is True, report["left_out"])
        check("1 repair of a ticket that is in no block above" in text
              and "of a ticket in no block: that cost is in none" in text and "cost counted with the ticket" not in text, text)
    report, text, _lines = told(on(1), on(2, OPUS))
    check("repair_in_no_line" not in report["left_out"] and "in no block" not in text, text)
    # An open repair and a cancelled one have no cost to lose yet, so neither is said to be in no block.
    for state in ("in_progress", "cancelled"):
        report = model_results.report({"tickets": [fact(1, round_(), round_(model=OPUS))], "finished": 1, "cancelled": 0,
                                       "causes": [{"id": "PGU-2", "first": "PGU-1", "state": state}]})
        check("repair_in_no_line" not in report["left_out"], (state, report["left_out"]))

    # Two models compared: a repair's tokens are on neither side again. Ten tickets each, one of Opus's repairing Sonnet's.
    ten = [on(n) for n in range(1, 11)] + [on(n, OPUS, auditor=AUDITOR) for n in range(11, 21)]
    compared = told(*ten, repairs=((20, 1),))[0]["compared"]
    sides = {row["figure"]: sorted(row["tickets"]) for row in (*compared["tested"], *compared["too_few"])}
    check((sides["tokens"], sides["audit_tokens"], sides["rounds"]) == ([9, 10], [9, 10], [10, 10]), sides)


def made_up_tries(_cluster, _root: Path) -> None:
    """model-tries the same: how each part was paid, what is in no row, and what only repairs are."""
    from model_tries_use_test import HAIKU, one_ticket

    free = {"runtime": "hermes", "model": "nvidia/nemotron-4:free", "effort": "", "family": "nvidia", "waited_seconds": 60.0}
    plan, sdk = {"rated_usd": 1.0}, {"runtime": "claude-sdk", "rated_usd": 2.0}

    def work(number: int, first: dict, second: dict | None = None) -> dict:
        return {**one_ticket(first, first if second is None else second), "id": f"PGU-{number}"}

    def decision(number: int, runtime: str = "claude", effort: str = "high") -> dict:
        return {"ticket_id": f"PGU-{number}", "role": "main", "level": 1, "guarded": False, "tried": False, "runtime": runtime, "model": HAIKU,
                "effort": effort, "ways": ["plan:claude"], "decided_at": 900.0, "ended_why": "", "state": "done"}

    def told(tickets: list, decisions: list, repairs: tuple = (), causes: tuple = ((2, 1),)) -> tuple[dict, dict, str]:
        facts = {"settings": {"enabled": True, "one_in": 5, "pinned": []}, "mappings": {}, "decisions": decisions, "tickets": tickets,
                 "repairs": list(repairs), "causes": [{"id": f"PGU-{r}", "first": f"PGU-{f}", "state": "done"} for r, f in causes],
                 "levels": {"1": {"changes": [], "state": {"plan": "default_claude_max_5x"}}}}
        report = model_outcomes.report(facts)
        found = {t["id"]: t for t in model_outcomes.outcomes(facts, plan=PLAN)}
        return found, report["levels"][0], model_outcomes.describe(report)

    def one(original: dict, repair: dict, runtime: str = "claude") -> tuple[dict, dict, str]:
        found, level, text = told([work(1, original)], [decision(1, runtime)], (work(2, repair),))
        return found["PGU-1"], level["rows"][0], text

    # The original on a plan, its repair on the credits.
    ticket, row, text = one(plan, sdk)
    check(ticket["usd"] == 4.0 and row["credits_usd"] == "$4.00 over 1" and "API credits used" in text, (ticket, row))
    # On a free provider: its waiting counts too, and the row says so.
    ticket, row, text = one(plan, free)
    check(ticket["waited"] == 120.0 and row["waited"] == "2m over 1" and "Waited, repairs included" in text, (ticket["waited"], row["waited"], text))
    # Nothing paid that way: a plan's row says no dollars and no waiting, as before.
    ticket, row, text = one(plan, plan)
    check((ticket["usd"], ticket["waited"], row["credits_usd"], row["waited"]) == (None, None, None, None) and "API credits" not in text, row)
    # The original on the credits: its own, and its repair's.
    check(one(sdk, plan, "claude-sdk")[0]["usd"] == 4.0 and one(sdk, sdk, "claude-sdk")[0]["usd"] == 8.0, "the original's own are kept")

    # A repair whose record is not whole leaves every figure unknown: an Audit round of it missing, and a role's work.
    whole = work(2, sdk)
    no_audit = {**whole, "rounds": [r for r in whole["rounds"] if not (r["audits"] and r["at"] == 2000.0)]}
    silent = {**whole, "stays": [*whole["stays"], {"kind": "implementation", "role": "app", "handed": 4200.0, "left": 4300.0, "to": "review"}]}
    for repair in (no_audit, silent):
        found, level, _text = told([work(1, plan)], [decision(1)], (repair,))
        ticket, row = found["PGU-1"], level["rows"][0]
        check(ticket["used"] == model_outcomes.model_cost.UNKNOWN and ticket["requests"] is None and ticket["usd"] is None, ticket)
        check(row["credits_usd"] == "not known (1 left out)", ("unknown dollars are said, not left off", row["credits_usd"]))
    # A repair that nobody reviewed used none of Audit's: the first ticket's use is still known.
    reviewless = {**work(2, plan), "rounds": [r for r in work(2, plan)["rounds"] if not r["audits"]], "answers": [],
                  "stays": [{"kind": "implementation", "role": "main", "handed": 1000.0, "left": 1900.0, "to": "final"},
                            {"kind": "final", "role": "director", "handed": 5000.0, "left": 5900.0, "to": "done"}]}
    found, _level, _text = told([work(1, plan)], [decision(1)], (reviewless,))
    check(found["PGU-1"]["used"].points is not None and found["PGU-1"]["requests"] == 30, ("a repair nobody reviewed", found["PGU-1"]["used"]))
    # A repair's model with no list price is named, though the repair was no try.
    unpriced = work(2, {"model": "claude-nobody-knows-1"})
    facts = {"settings": {"enabled": True, "one_in": 5, "pinned": []}, "mappings": {}, "decisions": [decision(1)], "tickets": [work(1, plan)],
             "repairs": [unpriced], "causes": [{"id": "PGU-2", "first": "PGU-1", "state": "done"}], "levels": {}}
    check("claude-nobody-knows-1" in model_outcomes.report(facts)["no_rate"], "no rate for the repair's model")

    # A repair that was itself a try, of the same setting: each figure of the row is over the first ticket alone.
    found, level, text = told([work(1, sdk), work(2, sdk)], [decision(1, "claude-sdk"), decision(2, "claude-sdk")])
    row = level["rows"][0]
    check((row["tickets"], row.get("repairs"), row.get("repaired")) == (2, 1, 1), row)
    check(row["credits_usd"] == "$8.00 over 1" and row["tokens"]["input"] == 80, ("counted once", row["credits_usd"], row["tokens"]))
    check(row["requests"] == "40 over 1", ("the repair's requests are on the first ticket alone", row["requests"]))
    check("repairs_in_no_row" not in row and "repairs_in_no_row" not in level and "in no row" not in text, text)
    # A row that is only repairs says so: nothing in it is unknown.
    # The repair is built and decided at another effort than the original, so it is alone in its row.
    second = work(2, {**sdk, "effort": "max"})
    found, level, text = told([work(1, sdk), second], [decision(1, "claude-sdk"), decision(2, "claude-sdk", "max")])
    row = next(r for r in level["rows"] if "max" in r["setting"])
    check([row[key] for key in ("use", "costs_us", "requests", "credits_usd")] == [ticket_causes.NONE_HERE] * 4, row)
    check(text.count(ticket_causes.NONE_HERE) == 5, ("use, cost to us, credits, tokens and requests", text))

    # The first ticket is no evidence here: its repair's cost is in no row, and that is said.
    found, level, text = told([work(1, {**plan, "fallback": True}), work(2, plan)], [decision(1), decision(2)])
    row = level["rows"][0]
    check(found["PGU-1"]["why"] and (row.get("repairs"), row.get("repairs_in_no_row"), level.get("repairs_in_no_row")) == (1, 1, 1), (row, level))
    check("but 1 of a ticket in no row: that cost is in none" in text and "1 repair of a ticket that is in no row" in text, text)
    # Also when the repair was no try of its own.
    _found, level, text = told([work(1, {**plan, "fallback": True})], [decision(1)], (work(2, plan),))
    check(level.get("repairs_in_no_row") == 1 and "1 repair of a ticket that is in no row" in text, level)


def tree_before(into: Path, migration: Path) -> Path:
    """The scripts as they stood before `migration` joined the tree."""
    def git(*args: str) -> bytes:
        return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True).stdout

    adding = git("log", "--format=%H", "--diff-filter=A", "--", str(migration.relative_to(ROOT))).decode().split()
    with tarfile.open(fileobj=io.BytesIO(git("archive", f"{adding[-1]}^" if adding else "HEAD", "scripts"))) as tar:
        tar.extractall(into, filter="data")
    check(not (into / "scripts/ticket_board/migrations" / migration.name).exists(), "the before tree predates the change")
    return into


def upgraded_undo(cluster, root: Path) -> None:
    """Recommendations made before the commit was stored get the one they were given for, once."""
    old = build_board(cluster, "undoold", before=tree_before(root / "beforeundo", UNDO))
    tickets = [f"PGU-{n}" for n in range(1, 8)]
    for ticket in tickets:
        fixture.seed_postgres_ticket(old, ticket, title=ticket, assignee="director")
    # PGU-2: filed with cause commit 1111111, judged anew and corrected since. PGU-3: no filing record. PGU-4: neither
    # that nor a judgment. PGU-5: no undo recommended. PGU-6: filed with no cause, and one said by hand since.
    repairs = ", ".join(f"('PGU-{n}', 1, 'PGU-1', '3333333', '{'' if n == 5 else 'why'}', 'detective')" for n in range(2, 7))
    failures = ", ".join(f"(1, 's{n}', 'detective', 'product', 'corrected', '2222222', now(), 'PGU-{n}')" for n in (2, 3, 5, 6))
    audit = ", ".join(f"('PGU-{n}', 'director', '{reason}', 'caused_by', '{{\"commit\": \"{commit}\"}}')" for n, reason, commit in (
        (2, "Filed by test batch 1", "1111111"), (2, "Set caused by PGU-1", "4444444"), (6, "Set caused by PGU-1", "4444444")))
    fixture.psql(old, "BEGIN; SET LOCAL session_replication_role = replica; "
                      "INSERT INTO ticket_board.test_batches (id, commit_hash, reason, state, started_by, finished_at) "
                      "VALUES (1, 'abc1234', 'by_hand', 'failed', 'director', now()); "
                      "INSERT INTO ticket_board.test_batch_repairs (ticket_id, batch_id, cause_ticket_id, cause_commit, undo, filed_by) "
                      f"VALUES {repairs}; INSERT INTO ticket_board.test_batch_failures (batch_id, suite, recorded_by, fault, commit_verdict, "
                      f"judged_commit, judged_at, ticket_id) VALUES {failures}; INSERT INTO ticket_board.ticket_field_audit (ticket_id, actor, "
                      f"reason, field, new_value) VALUES {audit}; COMMIT;")
    given = ("SELECT string_agg(ticket_id || ':' || coalesce(undo_commit, '-'), ' ' ORDER BY ticket_id) "
             "FROM ticket_board.test_batch_repairs;")
    wanted = "PGU-2:1111111 PGU-3:2222222 PGU-4:3333333 PGU-5:- PGU-6:2222222"
    fixture.psql(old, UNDO.read_text())  # by itself: rbac.sql, run after it, would hide a grant left open
    check(fixture.psql(old, given).strip() == wanted, fixture.psql(old, given))
    open_to_all = fixture.psql(old, "SELECT string_agg(p.proname, ' ') FROM pg_proc p WHERE p.pronamespace = 'ticket_board'::regnamespace "
                                    "AND p.proname IN ('test_batch_facts', 'file_test_batch_ticket', 'tell_test_batch_result') "
                                    "AND has_function_privilege('public', p.oid, 'EXECUTE');").strip()
    check(open_to_all == "", ("the migration leaves none of its functions to everybody", open_to_all))
    # Run again after the cause was corrected, it gives none another commit.
    fixture.psql(old, "UPDATE ticket_board.test_batch_repairs SET cause_commit = '5555555';")
    migrate(old)
    check(fixture.psql(old, given).strip() == wanted, fixture.psql(old, given))


def upgraded(cluster, root: Path) -> None:
    """A board from before this change, upgraded, is a fresh one in the same place."""
    before = tree_before(root / "before", MIGRATION)
    old = build_board(cluster, "old", before=before)
    # Repairs a batch filed before causes were recorded: with a commit, without one, of a ticket that records none, and
    # of no ticket at all.
    for ticket in ("PGU-1", "PGU-2", "PGU-3", "PGU-4", "PGU-5", "PGU-6"):
        fixture.seed_postgres_ticket(old, ticket, title=ticket, assignee="director")
    fixture.psql(old, "BEGIN; SET LOCAL session_replication_role = replica; "
                      "UPDATE ticket_board.tickets SET commit_hash = 'ABCDEF1234567' WHERE id = 'PGU-1'; "
                      "INSERT INTO ticket_board.test_batches (id, commit_hash, reason, state, started_by, finished_at) "
                      "VALUES (1, 'abc1234', 'by_hand', 'failed', 'director', now()); "
                      "INSERT INTO ticket_board.test_batch_repairs (ticket_id, batch_id, cause_ticket_id, cause_commit, filed_by) VALUES "
                      "('PGU-3', 1, 'PGU-1', '1111111', 'detective'), ('PGU-4', 1, 'PGU-1', NULL, 'director'), "
                      "('PGU-5', 1, 'PGU-2', NULL, 'detective'), ('PGU-6', 1, NULL, '2222222', 'detective'); COMMIT;")
    migrate(old)

    def carried() -> tuple[str, str]:
        return tuple(fixture.psql(old, f"SELECT string_agg(ticket_id || ':' || cause_ticket_id || ':' || coalesce(cause_commit, '-'){more}, ' ' "
                                       f"ORDER BY ticket_id) FROM ticket_board.{table} WHERE cause_ticket_id IS NOT NULL;").strip()
                     for table, more in (("ticket_causes", " || ':' || set_by"), ("test_batch_repairs", "")))

    check(carried() == ("PGU-3:PGU-1:1111111:detective PGU-4:PGU-1:abcdef1234567:director PGU-5:PGU-2:-:detective",
                        "PGU-3:PGU-1:1111111 PGU-4:PGU-1:abcdef1234567 PGU-5:PGU-2:-"), carried())
    # Run again, the migration brings back none that was cleared since.
    fixture.psql(old, "SET ROLE ticket_board_service; SELECT set_config('ticket_board.caller_role', 'director', false); "
                      "SELECT ticket_board.set_ticket_cause('PGU-3', NULL, NULL);")
    fixture.psql(old, MIGRATION.read_text())
    # As an upgrade runs them, the later ones follow: SYRD-1265 replaced one of its functions since.
    fixture.psql(old, next(MIGRATION.parent.glob("pgu*_syrd1265_known_faults.sql")).read_text())
    fixture.psql(old, UNDO.read_text())  # and SYRD-1254 two of them again
    fixture.psql(old, RESTART.read_text())  # and SYRD-1262 one
    fixture.psql(old, RATED.read_text())  # and SYRD-1253 the filing again
    fixture.psql(old, CORNERS.read_text())  # and SYRD-1277 the telling
    check(carried()[0].startswith("PGU-4:") and "PGU-3" not in carried()[0], carried())
    fresh = build_board(cluster, "fresh")

    def shape(admin: str) -> str:
        names = ", ".join(f"'{name}'" for name in FUNCTIONS)
        return fixture.psql(admin, f"""
            SELECT pg_get_functiondef(p.oid) || coalesce(p.proacl::text, '')
              FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = 'ticket_board' AND p.proname IN ({names}) ORDER BY p.proname;
            SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns
             WHERE table_schema = 'ticket_board' AND table_name = 'ticket_causes' ORDER BY ordinal_position;
            SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = 'ticket_board.ticket_causes'::regclass ORDER BY conname;
            SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'ticket_board' AND tablename = 'ticket_causes' ORDER BY 1;
            SELECT grantee, privilege_type FROM information_schema.role_table_grants
             WHERE table_schema = 'ticket_board' AND table_name = 'ticket_causes' AND grantee <> 'postgres' ORDER BY 1, 2;""")

    check(shape(old) == shape(fresh) and "set_ticket_cause" in shape(fresh), (shape(old)[:400], shape(fresh)[:400]))
    # Run alone, the migration keeps the functions from everyone who has no grant.
    bare = build_board(cluster, "bare", before=before)
    fixture.psql(bare, MIGRATION.read_text())
    for name in ("set_ticket_cause(text,text,text)", "repair_causes()", "ticket_cause_status(text)", "cause_writer()",
                 "ticket_first_cause(text)", "file_test_batch_ticket(bigint,text[],text,text,text,text)", "tell_test_batch_result(bigint)"):
        check(fixture.psql(bare, f"SELECT has_function_privilege('public', 'ticket_board.{name}', 'EXECUTE');").strip() == "f", name)
    fixture.psql(bare, RATED.read_text())  # its two forms of filing, the old one replaced
    for name in ("file_test_batch_ticket(bigint,text[],text,text,text,text)",
                 "file_test_batch_ticket(bigint,text[],text,text,text,text,integer,text)"):
        check(fixture.psql(bare, f"SELECT has_function_privilege('public', 'ticket_board.{name}', 'EXECUTE');").strip() == "f", name)


def copies(_cluster, _root: Path) -> None:
    text = MIGRATION.read_text()
    names = re.findall(r"CREATE OR REPLACE FUNCTION ticket_board\.(\w+)\(", text)
    check(sorted(names) == sorted(FUNCTIONS), names)
    try:
        schema_function_drift.assert_no_drift(*names)
    except AssertionError as exc:
        check(False, str(exc))
    # SYRD-1254 replaced two in place, SYRD-1262 one, SYRD-1253 the filing again, and SYRD-1277 the telling.
    later = {"tell_test_batch_result": CORNERS.name, "file_test_batch_ticket": RATED.name, "model_try_facts": RESTART.name}
    check(all(schema_function_drift.owning_migration(name).name.endswith(later.get(name, MIGRATION.name)) for name in names),
          "the newest copy")
    schema = schema_function_drift.SCHEMA.read_text()
    table = text[text.index("CREATE TABLE IF NOT EXISTS ticket_board.ticket_causes"):text.index("-- The first ticket of a chain")]
    check(table in schema, "schema.sql carries the table as the migration makes it")
    added = UNDO.read_text()
    try:
        schema_function_drift.assert_no_drift(*re.findall(r"CREATE OR REPLACE FUNCTION ticket_board\.(\w+)\(", added))
    except AssertionError as exc:
        check(False, str(exc))
    column = added[added.index("-- SYRD-1254: the commit an undo"):added.index("-- Recommendations made before")]
    check(column.strip() in schema, "schema.sql carries the column as the migration adds it")


if __name__ == "__main__":
    raise SystemExit(run("ticket_causes_test", copies, made_up, made_up_results, made_up_tries, page, the_field, the_figures,
                         mixed_payment, trials_nowhere, among_others, filed, the_tries, upgraded, upgraded_undo))
