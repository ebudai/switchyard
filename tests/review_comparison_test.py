#!/usr/bin/env python3
"""SYRD-1082: the comparison's figures, worked out by hand.

A small set of tickets done on a real board: a round only for a rebase, a fallback in the middle, a ticket without a
commit, one another role finished, and too few to judge. Then the rules that need more tickets than that.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from review_trial_board import NAME, Board, Repo, check, read_cli, run  # noqa: E402
from scripts.ticket_board import read_client, review_comparison  # noqa: E402


def period(board: Board, ticket: str, kind: str, *hours: float | None) -> None:
    """Give the ticket's stays of this kind, in order, these exact lengths; None is one that was never handed over."""
    ids = board.sql(f"SELECT string_agg(id::text, ',' ORDER BY id) FROM ticket_board.ticket_stage_periods WHERE ticket_id = '{ticket}' "
                    f"AND kind = '{kind}' AND left_at IS NOT NULL;").split(",")
    assert len(ids) == len(hours), (ticket, kind, ids, hours)
    for number, length in zip(ids, hours):
        if length is None:
            check(board.sql(f"SELECT handed_at IS NULL FROM ticket_board.ticket_stage_periods WHERE id = {number};") == "t", (ticket, "handed"))
            continue
        board.sql(f"UPDATE ticket_board.ticket_stage_periods SET left_at = handed_at + interval '{length * 3600} seconds' WHERE id = {number};")


def by_hand(cluster, root: Path) -> None:
    """Six tickets of level 2, and every figure of them worked out beforehand."""
    repo = Repo(root / "hand")
    board = Board(cluster, "hand", repo)
    base, moved = repo.main
    try:
        A, B, C, D, E, F = (f"PGU-{n}" for n in range(11, 17))
        board.seed(A, B, C, D, E, F)
        board.sql("INSERT INTO ticket_board.ticket_complexity (ticket_id, complexity, reason, set_by) SELECT id, 2, 'x', 'director' "
                  "FROM ticket_board.tickets;")

        # As the listener keeps it: the model each pane runs, which a commit is recorded with.
        board.sql("INSERT INTO ticket_board.listener_health (pid, connected_at, panes) VALUES (1, clock_timestamp(), '{\"app\": {\"model\": \"claude-opus-5-5\"}, "
                  "\"main\": {\"model\": \"gpt-6.1-sol\"}}') ON CONFLICT (singleton) DO UPDATE SET panes = EXCLUDED.panes;")

        def implement(ticket: str, role: str, commit: str | None, **session) -> None:
            if role == "main":
                session = {"runtime": "codex", "model": "gpt-6.1-sol", **session}
            board.handed(ticket, role, **session)
            if commit:
                board.do(ticket, "submit_to_audit", role, commit_hash=commit)
            else:
                board.do(ticket, "submit_to_audit_without_commit", role, reason="nothing to commit")
            board.handed(ticket, "audit", tokens=1000)

        def close(ticket: str) -> None:
            commit = board.ticket(ticket)["commit_hash"]
            board.do(ticket, "mark_done", "director", **({"commit_hash": commit} if commit else {}))

        def start(ticket: str, role: str) -> None:
            board.do(ticket, "route", "director", state="in_progress", assignee=role)

        # A: app, before the trial. One round, nothing to fix.
        start(A, "app")
        implement(A, "app", repo.commit("a", base, {"a.txt": "a\n"}), tokens=500)
        board.do(A, "audit_sign_off", "audit", text="ok", problems=0, review_effort="less", needed_complexity=2)
        close(A)
        check("ok" in board.trial(do="start", role="app", name=NAME, model="claude-opus-5-5"), "started")

        # B: on trial. Round 1 finds 3; round 2's work is right but main moved: a rebase and nothing else; round 3 approves.
        start(B, "app")
        implement(B, "app", repo.commit("b1", base, {"b.txt": "b\n"}), tokens=100)
        board.do(B, "audit_kick_back", "audit", reason="three things", problems=3, review_effort="more", needed_complexity=3)
        implement(B, "app", repo.commit("b2", base, {"b.txt": "b, fixed\n", "shared.txt": "one\ntwo, changed\nthree\n"}), session="s2", tokens=200)
        board.do(B, "audit_kick_back", "audit", reason="rebase it", problems=0, review_effort="less")
        implement(B, "app", repo.commit("b3", moved, {"b.txt": "b, fixed\n", "shared.txt": "zero\none\ntwo, changed\nthree\n"}), session="s3", tokens=300)
        board.do(B, "audit_sign_off", "audit", text="ok", problems=0, review_effort="normal")
        board.do(B, "director_kick_back", "director", reason="missed", missed_problems=2)
        implement(B, "app", repo.commit("b4", moved, {"b.txt": "b, fixed again\n"}), session="s4", tokens=400)
        board.do(B, "audit_sign_off", "audit", text="ok", problems=0, review_effort="normal", needed_complexity=2)
        close(B)

        # C: on trial, and the role falls back to another model in the middle of it.
        start(C, "app")
        board.handed(C, "app", tokens=100)
        board.sql("INSERT INTO ticket_board.role_provider_fallbacks (role, fallback_index, primary_runtime, from_runtime, fallback_runtime, fallback_model, "
                  "reason) VALUES ('app', 1, 'claude', 'claude', 'agy', 'gemini-4-neon-high', 'quota');")
        implement(C, "app", repo.commit("c", base, {"c.txt": "c\n"}), runtime="agy", model="gemini-4-neon-high", session="fb")
        board.sql("UPDATE ticket_board.role_provider_fallbacks SET ended_at = clock_timestamp();")
        board.do(C, "audit_sign_off", "audit", text="ok", problems=0, review_effort="normal")
        close(C)

        # D: on trial, and finished without a commit.
        start(D, "app")
        implement(D, "app", None)
        board.do(D, "audit_sign_off", "audit", text="ok", problems=0, review_effort="normal")
        close(D)

        # E: given to the role on trial, finished by main.
        start(E, "app")
        board.do(E, "reassign", "director", assignee="main", reason="load")
        implement(E, "main", repo.commit("e", base, {"e.txt": "e\n"}), tokens=100)
        board.do(E, "audit_sign_off", "audit", text="ok", problems=0, review_effort="normal")
        close(E)

        # F: main's own. Two rounds with work in both, on the same base; its second session's tokens were never read.
        start(F, "main")
        implement(F, "main", repo.commit("f1", base, {"f.txt": "f\n"}), tokens=700)
        board.do(F, "audit_kick_back", "audit", reason="one thing", problems=1, review_effort="normal")
        implement(F, "main", repo.commit("f2", base, {"f.txt": "f, fixed\n"}), session="s2")
        board.do(F, "audit_sign_off", "audit", text="ok", problems=0, review_effort="normal")
        close(F)

        check(board.sql("SELECT count(*) FROM ticket_board.ticket_stage_periods WHERE handed_at IS NOT NULL AND left_at >= handed_at "
                        f"AND ticket_id = '{B}';") == "8", "the hand-over starts each stay, and the move ends it")
        bases = board.sql(f"SELECT string_agg(base_commit, ',' ORDER BY id) FROM ticket_board.ticket_review_answers "
                          f"WHERE ticket_id = '{B}' AND problems IS NOT NULL;").split(",")
        check(bases == [base, base, moved, moved], "each verdict is kept with the base its commit stood on")
        period(board, A, "implementation", 1); period(board, A, "review", 0.5)  # noqa: E702
        period(board, B, "implementation", 2, 1, 0.5, 0.5); period(board, B, "review", 1, 0.25, 0.25, 0.5)  # noqa: E702
        period(board, F, "implementation", 4, 2); period(board, F, "review", 1, 1)  # noqa: E702

        report = board.trial(do="report", name=NAME)["ok"]["report"]
        check((report["marked"], report["compared"], report["without_commit"], report["not_finished"]) == (4, 1, [D], []), report)
        check([(t["id"], t["why"]) for t in report["apart"]] == [
            (C, "it fell back to agy / gemini-4-neon-high"), (E, "main worked on it")], report["apart"])
        check(report["tickets"] == [{"id": B, "level": 2, "ran_on": ["claude / claude-opus-5-5"]}], report["tickets"])
        level, = report["levels"]
        check(level["level"] == 2 and [g["tickets"] for g in level["groups"].values()] == [1, 2, 1], level["groups"])
        figures = {who: {k: (f["median"], f["tickets"]) for k, f in group["figures"].items()} for who, group in level["groups"].items()}
        check(figures["trial"] == {
            "visits": (4, 1), "rounds": (3, 1), "rebases": (1, 1), "docs": (0, 1), "problems": (3, 1), "effort": (0, 1),
            "implementer_tokens": (1000, 1), "audit_tokens": (4000, 1), "implementation_seconds": (4 * 3600, 1),
            "review_seconds": (2 * 3600, 1), "final_returns": (1, 1), "missed": (2, 1)}, figures["trial"])
        # The others are A and F: the medians of two are the middle of them, and F's tokens are not known.
        check(figures["others"] == {
            "visits": (1.5, 2), "rounds": (1.5, 2), "rebases": (0, 2), "docs": (0, 2), "problems": (0.5, 2), "effort": (-0.5, 2),
            "implementer_tokens": (500, 1), "audit_tokens": (1500, 2), "implementation_seconds": (3.5 * 3600, 2),
            "review_seconds": (1.25 * 3600, 2), "final_returns": (0, 2), "missed": (0, 2)}, figures["others"])
        check(figures["before"]["implementation_seconds"] == (3600, 1) and figures["before"]["rounds"] == (1, 1), figures["before"])
        check(level["groups"]["trial"]["efforts"] == {"more": 1, "less": 1, "normal": 2}, level["groups"]["trial"])
        check(level["groups"]["trial"]["level_verdicts"] == {"fit": 1}, "Audit's last word on the level")
        check(level["enough"] == {"others": False, "before": False}, level["enough"])
        text = review_comparison.describe(report)
        for words in ("Too few tickets to judge against all others: 1 and 2; 10 are needed on each side.",
                      f"Apart: {C}, it fell back to agy / gemini-4-neon-high", "4 marked: 1 compared, 2 counted apart, 1 left out without a commit",
                      "Complexity 2: trial 1 ticket; all others 2 tickets; app before 1 ticket", "4h 00m (1)", "less to normal (2) *", "3h 30m (2) *"):
            check(words in text, (words, text))
        check("score" not in text.lower(), "no single score")
        both = board.trial(do="report")["ok"]["report"]
        check([(t["name"], t["marked"]) for t in both["trials"]] == [(NAME, 4)] and
              [(row["level"], row["groups"]["others"]["tickets"]) for row in both["levels"]] == [(2, 2)], both)
        check(NAME in review_comparison.describe_baseline(both), "with no name, every trial and what it will be compared with")

        # G was never recorded as handed over, so how long it took is not known. H waited for main, who was never handed it,
        # and was worked by ops: the waiting is no work, and does not make ops's hour unknown.
        G, H = "PGU-17", "PGU-18"
        board.seed(G, H)
        board.sql(f"INSERT INTO ticket_board.ticket_complexity (ticket_id, complexity, reason, set_by) VALUES ('{G}', 1, 'x', 'director'), "
                  f"('{H}', 3, 'x', 'director');")
        start(G, "main")
        board.do(G, "submit_to_audit", "main", commit_hash=repo.commit("g", base, {"g.txt": "g\n"}))
        start(H, "main")
        board.do(H, "reassign", "director", assignee="ops", reason="load")
        implement(H, "ops", repo.commit("h", base, {"h.txt": "h\n"}))
        period(board, H, "implementation", None, 1)
        for ticket in (G, H):
            board.do(ticket, "audit_sign_off", "audit", text="ok", problems=0, review_effort="normal")
            close(ticket)
        times = {row["level"]: row["groups"]["others"]["figures"]["implementation_seconds"]
                 for row in board.trial(do="report")["ok"]["report"]["levels"]}
        check(times[1] == {"median": None, "tickets": 0}, ("no hand-over recorded: not known", times))
        check(times[3] == {"median": 3600, "tickets": 1}, ("reassigned while it waited: the time of who worked on it", times))

        # The Director's command itself.
        with mock.patch.dict(os.environ, {"TICKET_BOARD_WRITE_TOKEN": board.server.write_token}), \
                mock.patch.object(read_client, "DEFAULT_BOARD_URL", "http://elsewhere.invalid"), \
                mock.patch("scripts.ticket_board.write_client.DEFAULT_WRITE_TOKEN", board.server.write_token):
            check(text in read_cli(board, "trial", NAME, role="director"), read_cli(board, "trial", NAME, role="director"))
            check(json.loads(read_cli(board, "trial", NAME, "--json", role="director").split("\n", 1)[1]) == report, "and as JSON")
    finally:
        board.close()


def fact(number: int, *, level: int | None = 1, trials: dict | None = None, rounds: int = 1, past: dict | None = None, **more) -> dict:
    reviews = [{"action": "audit_kick_back", "problems": 1, "effort": "normal", "base": "b"} for _ in range(rounds - 1)]
    reviews += [{"action": "audit_sign_off", "problems": 0, "effort": "normal", "base": "b"}] if rounds else []
    return {"id": f"PGU-{number}", "done": True, "closed": True, "commit": True, "done_at": 200.0, "level": level, "level_verdict": None,
            "role": "app", "trials": trials or {}, "first_work_at": 150.0, "past": past, "reviews": reviews, "final_returns": 0,
            "sessions": [{"role": "app", "runtime": "claude", "model": "", "family": "claude", "fallback": False}],
            "missed_answers": 0, "missed": 0, "implementation_seconds": 60, "implementation_periods": True, "review_seconds": 60,
            "implementer_tokens": None, "audit_tokens": 5, **more}


def arithmetic(_cluster, _root: Path) -> None:
    """The rules that need more tickets than a board test should make."""
    trial = {"id": 7, "name": "t", "role": "app", "runtime": "claude", "model": "", "family": "claude", "by_hand": False,
             "started_at": 100.0, "stopped_at": None}
    on = {"7": False}

    def compared(tickets: list[dict], **of) -> dict:
        return review_comparison.compare({"trials": [{**trial, **of}], "tickets": tickets, "since": 50.0}, "T")

    mine = [fact(n, trials=on, rounds=1 + n % 3) for n in range(10)]
    rest = [fact(100 + n, rounds=n + 1, role="main") for n in range(10)]
    enough = compared([*mine, *rest])["levels"][0]
    check(enough["enough"] == {"others": True, "before": False}, "ten on each side are enough")
    check(enough["groups"]["trial"]["figures"]["rounds"] == {"median": 2, "tickets": 10}
          and enough["groups"]["others"]["figures"]["rounds"] == {"median": 5.5, "tickets": 10}, enough["groups"])
    check(enough["enough_by_figure"]["rounds"]["others"] and not enough["enough_by_figure"]["implementer_tokens"]["others"],
          "a figure few of them have is too few to judge")
    check(not compared([*mine[:9], *rest])["levels"][0]["enough"]["others"], "nine are not")
    # Only the same level, no other trial's tickets, and the role's own only from before the trial.
    mixed = compared([*mine, fact(200, level=2), fact(201, trials={"8": False}), fact(202, done_at=99.0), fact(203, done_at=101.0),
                      fact(204, role="main", done_at=99.0), fact(205, level=None)])
    groups = mixed["levels"][0]["groups"]
    check(len(mixed["levels"]) == 1 and (groups["others"]["tickets"], groups["before"]["tickets"]) == (3, 1), groups)
    apart = {t["id"]: t["why"] for t in compared([
        fact(1, trials=on, first_work_at=99.0), fact(2, trials={"7": True}, first_work_at=99.0), fact(3, trials=on, sessions=[]),
        fact(4, trials=on, sessions=[{"role": "app", "runtime": "codex", "model": "", "family": "openai", "fallback": False}])])["apart"]}
    check(apart == {"PGU-1": "work on it began before the trial", "PGU-3": "the board has no record of what model did it",
                    "PGU-4": "it ran on codex / model not recorded"}, apart)
    # What it ran on: the same runtime can run another family's model, and a context size is not another model.
    ran = lambda number, runtime, model, family: fact(number, trials=on, sessions=[  # noqa: E731
        {"role": "app", "runtime": runtime, "model": model, "family": family, "fallback": False}])
    gemini = compared([ran(1, "agy", "gemini-4-neon-high", "gemini"), ran(2, "agy", "claude-opus-5-5-high", "claude")], runtime="agy", family="gemini")
    check(gemini["compared"] == 1 and [(t["id"], t["why"]) for t in gemini["apart"]] == [("PGU-2", "it ran on agy / claude-opus-5-5-high")], gemini["apart"])
    opus = compared([ran(1, "claude", "claude-opus-5-5[1m]", "claude"), ran(2, "claude", "claude-opus-5-6", "claude")], model="claude-opus-5-5")
    check(opus["compared"] == 1 and [(t["id"], t["why"]) for t in opus["apart"]] == [("PGU-2", "it ran on claude / claude-opus-5-6")], opus["apart"])
    check(compared([fact(1, trials=on, done=False, closed=False), fact(2, trials=on, done=False)])["not_finished"] == ["PGU-1"], "unfinished")

    def kick(base: str | None, problems: int, action: str = "audit_kick_back") -> dict:
        return {"action": action, "base": base, "problems": problems, "effort": "normal"}
    end = kick("new", 0, "audit_sign_off")
    for review, expected, why in ((kick("old", 0), {0}, "nothing to fix, and a new base"), (kick("old", 1), set(), "something to fix, on a new base"),
                                  (kick("new", 0), set(), "no rebase"), (kick(None, 0), set(), "the base is not known"),
                                  (kick("old", 0, "audit_documentation_kick_back"), set(), "for documentation")):
        check(review_comparison.rebase_only([review, end]) == expected, why)
    # Approved, and returned by the Publisher for a moved main alone: one look, unless Audit then found something.
    passed = {**kick("old", 0, "audit_sign_off"), "parent_return": True}
    for after, expected in (("audit_sign_off", {0}), ("audit_kick_back", set())):
        check(review_comparison.rebase_only([passed, kick("new", 0, after)]) == expected, (after, "after the Publisher's return"))
    check(review_comparison.rebase_only([{**passed, "parent_return": False}, end]) == set(), "returned by somebody else: a round")
    # Findings ignored cost the same whether or not main moved: three found, only a rebase, the same three found, then fixed.
    for second in ("old", "new"):
        ignored = review_comparison.figures(fact(1, reviews=[kick("old", 3), kick(second, 3), kick(second, 0, "audit_sign_off")]), 50.0)
        check((ignored["rounds"], ignored["rebases"], ignored["problems"]) == (3, 0, 6), (second, ignored))
    docs = review_comparison.figures(fact(1, reviews=[
        {"action": "audit_documentation_kick_back", "problems": 4, "effort": "more", "base": "b"},
        {"action": "audit_sign_off", "problems": 0, "effort": "normal", "base": "b"}]), 50.0)
    check((docs["visits"], docs["rounds"], docs["docs"], docs["problems"], docs["effort"]) == (2, 1, 1, 0, 0.5), docs)
    check(review_comparison.figures(fact(1, final_returns=2, missed_answers=1, missed=3), 50.0)["missed"] is None,
          "one return without a number: how many were missed is not known")
    # A past ticket: only what is known. Reviews before the measuring leave every measured figure empty.
    known = {"visits", "implementation_seconds", "audit_tokens"}
    for past, expected in (({"reviews": 2, "implementation_seconds": 40}, known), ({"reviews": None, "implementation_seconds": None}, {"audit_tokens"})):
        old = review_comparison.figures(fact(1, past=past, rounds=1), 50.0)
        check({k for k, v in old.items() if v is not None} == expected, old)
    check(old is not None and review_comparison.figures(fact(1, past={"reviews": 2, "implementation_seconds": 40}), 50.0)["visits"] == 3, "past and measured add up")
    under_way = review_comparison.figures(fact(1, past={"reviews": 0, "implementation_seconds": 0}), 50.0)
    check(under_way["rounds"] == 1 and under_way["implementation_seconds"] == 60, "one that had not been reviewed yet is measured whole")


if __name__ == "__main__":
    raise SystemExit(run("review_comparison_test", arithmetic, by_hand))
