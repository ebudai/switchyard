#!/usr/bin/env python3
"""SYRD-1082: the User's own return from Final Sign-Off, on the board page.

The page may not show the new question, so the board does not ask it there: the return goes through, is counted, and
how many problems Audit missed is not known. The Director is asked on the same board. It runs on the host in a sweep,
because the page is only the User's when every directory above the project record is root's.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from board_ui_user_record import trust_board_ui_users  # noqa: E402
from review_trial_board import Board, Repo, check, run  # noqa: E402


def page_return(cluster, root: Path) -> None:
    trust_board_ui_users(root / "registry", [{"account": "board-ui-user", "uid": 4242424}], peer_uid=4242424)
    repo = Repo(root / "page")
    board = Board(cluster, "page", repo)
    good = {"text": "ok", "problems": 0, "review_effort": "normal"}
    try:
        board.seed("PGU-1")
        board.do("PGU-1", "route", "director", state="in_progress", assignee="app")

        def approved(text: str) -> str:
            commit = repo.commit("page", repo.main[0], {"p.txt": text})
            board.do("PGU-1", "submit_to_audit", "app", commit_hash=commit)
            board.do("PGU-1", "audit_sign_off", "audit", **good)
            check(board.where("PGU-1")[0] == "director_review", board.where("PGU-1"))
            return commit

        approved("one\n")
        answer = board.act("PGU-1", "director_kick_back", "director", reason="not yet")
        check("how many problems Audit missed" in answer.get("refused", ""), answer)
        answer = board.page("PGU-1", "director_kick_back", reason="not yet")
        check("ok" in answer and board.where("PGU-1")[0] == "in_progress", answer)
        check(board.ticket("PGU-1")["comments"][-1]["who"] == "user", "the return is the User's own")
        check(board.sql("SELECT count(*) FROM ticket_board.ticket_review_answers WHERE missed IS NOT NULL;") == "0", "no number is made up")
        board.do("PGU-1", "mark_done", "director", commit_hash=approved("two\n"))
        group = board.trial(do="report")["ok"]["report"]["levels"][0]["groups"]["others"]
        check(group["figures"]["final_returns"] == {"median": 1, "tickets": 1}, group["figures"])
        check(group["figures"]["missed"] == {"median": None, "tickets": 0}, group["figures"])
    finally:
        board.close()


if __name__ == "__main__":
    raise SystemExit(run("review_page_return_test", page_return))
