#!/usr/bin/env python3
"""SYRD-1102: a ticket that tries another model or effort looks like any other to everybody but the Director.

The same work on two boards with the same models. On one the setting is a try, on the other the level's own choice. Every
notice, answer, read route, page and read command is the same, and nothing names a try.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import json  # noqa: E402
from model_tries_board import HAIKU, SONNET, Repo, Tries, check  # noqa: E402
from review_trial_board import read_cli, run  # noqa: E402
from review_trial_unseen_test import plain, server_reads  # noqa: E402

SAME = ("claude", HAIKU, "medium")
READS = ("queue", "board", "director", "leases", "pause", "autonomous", "holds", "cohorts", "stall", "user-notices", "complexity",
         "complexity-catalog", "--help", "model-tries", "model-results", "trial")


def same_work(board: Tries, repo: Repo, *, tried: bool) -> dict[str, str]:
    seen: dict[str, str] = {}

    def look(when: str) -> None:
        for path in [*server_reads(), f"/api/tickets/{ticket}"]:
            seen[f"{when} GET {path}"] = plain(board.get(path))
        for role in ("main", "audit"):
            for argv in (["ticket", ticket], ["ticket", ticket, "--json"], ["comments", ticket], *([word] for word in READS)):
                seen[f"{when} {role} reads {' '.join(argv)}"] = plain(read_cli(board, *argv, role=role))
        seen[f"{when} comments"] = plain(board.sql("SELECT coalesce(json_agg(json_build_array(who, text) ORDER BY id)::text, '') FROM ticket_board.ticket_comments;"))
        seen[f"{when} queue"] = plain(board.sql("SELECT coalesce(json_agg(json_build_array(target_role, kind, message) ORDER BY id)::text, '') "
                                                "FROM ticket_board.ticket_notification_queue;"))
        seen[f"{when} trace"] = board.sql("SELECT count(*) FROM ticket_board.notification_trace;")

    board.draws(tried)
    ticket = board.new(1)
    check(board.start(ticket) == SAME and board.decision(ticket)["tried"] is tried, (tried, board.now_on("main")))
    board.handed(ticket, "main", model=HAIKU)
    look("in implementation")
    commit = lambda name, text: repo.commit(name, repo.main[0], {"new.txt": text})  # noqa: E731
    board.do(ticket, "submit_to_audit", "main", commit_hash=commit(f"one-{tried}", "work\n"))
    board.deliver()
    board.handed(ticket, "audit")
    look("in review")
    board.do(ticket, "audit_kick_back", "audit", reason="two things to fix", problems=2, review_effort="more", needed_complexity=1)
    board.deliver()
    board.handed(ticket, "main", model=HAIKU, session="relaunched")
    look("returned")
    board.do(ticket, "submit_to_audit", "main", commit_hash=commit(f"two-{tried}", "work, better\n"))
    board.deliver()
    board.handed(ticket, "audit", session="again")
    look("in review again")
    # SYRD-1262: not even to Audit, which gives the attempt up.
    board.do(ticket, "restart_attempt", "audit", reason="it misses the point", problems=5, review_effort="more")
    look("given up")
    board.deliver()
    check(board.now_on("main")[1:] == (SONNET, "high"), board.now_on("main"))
    board.handed(ticket, "main", model=SONNET, session="anew")
    look("done again")
    seen["notices"], seen["answers"] = plain(board.sent), plain(board.answers)
    seen["switches"] = plain(board.asked)
    return seen


def sameness(cluster, root: Path) -> None:
    repo = Repo(root / "same")
    seen = {}
    for tried in (True, False):
        board = Tries(cluster, f"same{int(tried)}", repo)
        try:
            if not tried:
                state = json.dumps({"best": {"plan:claude": "|".join(SAME)}, "before": {}, "cheaper": []})
                board.sql(f"INSERT INTO ticket_board.model_try_levels (level, state) VALUES (1, '{state}');")
            seen[tried] = same_work(board, repo, tried=tried)
        finally:
            board.close()
    check(seen[True].keys() == seen[False].keys() and len(seen[True]) > 150, len(seen[True]))
    differ = []
    for what in seen[True]:
        one, other = (re.sub(r"\b[0-9a-f]{40}\b|\b[0-9a-f]{12}\b", "SHA", seen[tried][what]) for tried in (True, False))
        if one != other:
            at = next((i for i, (a, b) in enumerate(zip(one, other)) if a != b), min(len(one), len(other)))
            differ.append(f"{what}: ...{one[max(0, at - 90):at + 90]!r} and ...{other[max(0, at - 90):at + 90]!r}")
        named = one.replace("invalid choice: 'model-tries'", "").replace("pgu1110_syrd1102_model_tries.sql", "")
        for word in ("model_tr", "model-tr", "model tr", "allowance_points", "rated_usd"):
            check(word not in named.replace("pgu1157_syrd1262_restart_attempt.sql", ""), f"{what} says {word}: {named[max(0, named.find(word) - 100):named.find(word) + 100]}")
    check(not differ, f"{len(differ)} differ:\n" + "\n".join(differ[:12]))
    for what, text in seen[True].items():
        if what.endswith("reads model-tries"):
            check(text.startswith("2\n") and "invalid choice: 'model-tries'" in text, f"{what}: {text[-300:]}")


if __name__ == "__main__":
    raise SystemExit(run("model_tries_unseen_test", sameness))
