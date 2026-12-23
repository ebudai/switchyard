#!/usr/bin/env python3
"""SYRD-1082: nobody but the Director can tell that a trial is on.

The same work is done on two boards, one with a trial and one without. Every notice, every answer to the implementer
and to Audit, every read route of the server, the board page and every read command are the same.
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

from review_trial_board import NAME, Board, Repo, check, read_cli, run  # noqa: E402
from scripts.ticket_board import extension_operations  # noqa: E402


def server_reads() -> list[str]:
    """Every GET route the server answers, taken from the server itself so that a new one is not forgotten."""
    text = (ROOT / "scripts/ticket_board/server.py").read_text()
    gets = text[text.index("def do_GET"):text.index("def serve_events")]
    exact = set(re.findall(r'parsed\.path == "([^"]+)"', gets)) - {"/events"}  # a stream, of what `quietly` checks
    prefixes = set(re.findall(r'parsed\.path\.startswith\("([^"]+)"\)', gets)) - {"/api/image/", "/api/thumb/", "/api/tickets/"}
    assert {"/", "/api/board"} <= exact and "/api/provider-fallbacks" in extension_operations.READ_ROUTES, exact
    return sorted(exact | set(extension_operations.READ_ROUTES) | {p + role for p in prefixes for role in ("app", "main", "audit")})


#: What differs between any two boards: times, ports and tokens. Nothing a trial could be read from.
VOLATILE = ((r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(\.\d+)?([+-]\d\d(:\d\d)?|Z)?", "TIME"), (r"127\.0\.0\.1:\d+", "HOST"),
            (r"TICKET_BOARD_WRITE_TOKEN = \"[^\"]*\"", "TOKEN"), (r"/same[01]-", "/same-"),
            (r'("(process_pid|pid|process_start_time|age_seconds|[a-z_]*seconds|[a-z_]*epoch|updated_ago|write_token)": )"?-?[\d.a-zA-Z_-]+"?', r"\1N"))


def plain(value: object) -> str:
    text = value.decode("utf-8", "replace") if isinstance(value, bytes) else value if isinstance(value, str) \
        else json.dumps(value, sort_keys=True, default=str)
    for pattern, name in VOLATILE:
        text = re.sub(pattern, name, text)
    return text


def same_work(board: Board, repo: Repo, *, trial: bool) -> dict[str, str]:
    """One piece of work on a role, start to finish, and everything anybody but the Director could see of it."""
    seen: dict[str, str] = {}

    def look(when: str) -> None:
        for path in [*server_reads(), "/api/tickets/PGU-701", "/api/tickets/PGU-702"]:
            seen[f"{when} GET {path}"] = plain(board.get(path))
        for role in ("app", "main", "audit"):
            for argv in (["ticket", "PGU-701"], ["ticket", "PGU-701", "--json"], ["comments", "PGU-701"], ["blockers", "PGU-701"],
                         ["queue"], ["queue", role], ["board"], ["board", "--all"], ["director"], ["leases"], ["pause"],
                         ["autonomous"], ["holds"], ["cohorts"], ["stall"], ["user-notices"], ["complexity"],
                         ["complexity-catalog"], ["--help"], ["trial"], ["trial", NAME]):
                seen[f"{when} {role} reads {' '.join(argv)}"] = plain(read_cli(board, *argv, role=role))
        seen[f"{when} field audit"] = board.sql("SELECT count(*) FROM ticket_board.ticket_field_audit;")
        seen[f"{when} comments"] = plain(board.sql("SELECT coalesce(json_agg(json_build_array(who, text) ORDER BY id)::text, '') "
                                                   "FROM ticket_board.ticket_comments;"))
        seen[f"{when} queue"] = plain(board.sql("SELECT coalesce(json_agg(json_build_array(target_role, kind, message) ORDER BY id)"
                                                "::text, '') FROM ticket_board.ticket_notification_queue;"))
        seen[f"{when} trace"] = board.sql("SELECT count(*) FROM ticket_board.notification_trace;")

    def quietly(**payload) -> None:
        """The Director's request, which tells no open page that anything changed."""
        signature = board.app.store_signature()
        with mock.patch.object(board.server, "events") as events:
            answer = board.trial(**payload)
        check("ok" in answer and not events.mock_calls, f"{payload}: {answer} {events.mock_calls}")
        check(board.app.store_signature() == signature, f"{payload} is no change the page's watcher sees")

    board.seed("PGU-701", "PGU-702")
    if trial:
        quietly(do="start", role="app", name=NAME, model="claude-opus-5-5")
        quietly(do="mark", ticket="PGU-702", name=NAME)
    # The trial the two boards are compared for is set by the Director; the rest is identical.
    for ticket, role in (("PGU-701", "app"), ("PGU-702", "main")):
        board.do(ticket, "route", "director", state="in_progress", assignee=role)
    board.deliver()
    for ticket, role in (("PGU-701", "app"), ("PGU-702", "main")):
        board.handed(ticket, role)
    look("in implementation")
    first = repo.commit("same-a-one", repo.main[0], {"new.txt": "work\n"})
    board.do("PGU-701", "submit_to_audit", "app", commit_hash=first)
    board.deliver()
    board.handed("PGU-701", "audit")
    look("in review")
    board.do("PGU-701", "audit_kick_back", "audit", reason="two things to fix", problems=2, review_effort="more")
    board.deliver()
    # A relaunch in the middle: what the role's new session is told to resume, and the notices it gets again.
    board.handed("PGU-701", "app", session="relaunched")
    look("returned")
    second = repo.commit("same-a-two", repo.main[0], {"new.txt": "work, better\n"})
    board.do("PGU-701", "submit_to_audit", "app", commit_hash=second)
    board.deliver()
    board.handed("PGU-701", "audit", session="again")
    board.do("PGU-701", "audit_sign_off", "audit", text="good", problems=0, review_effort="less")
    board.deliver()
    board.do("PGU-701", "director_kick_back", "director", reason="one more thing", missed_problems=1)
    board.deliver()
    look("returned from Final Sign-Off")
    if trial:
        quietly(do="report", name=NAME)
        quietly(do="stop", name=NAME)
        look_again = {**seen}
        look("returned from Final Sign-Off")
        check({k: v for k, v in seen.items() if not k.endswith("board-diagnostics")}
              == {k: v for k, v in look_again.items() if not k.endswith("board-diagnostics")},
              "reading a trial and stopping it leaves no trace")
    seen["notices"] = plain(board.sent)
    seen["answers"] = plain(board.answers)
    return seen


def sameness(cluster, root: Path) -> None:
    repo = Repo(root / "same")
    boards = {trial: Board(cluster, f"same{int(trial)}", repo) for trial in (True, False)}
    try:
        seen = {trial: same_work(board, repo, trial=trial) for trial, board in boards.items()}
        check(seen[True].keys() == seen[False].keys() and len(seen[True]) > 250, len(seen[True]))
        differ = []
        for what in seen[True]:
            commit = r"\b[0-9a-f]{40}\b|\b[0-9a-f]{12}\b"  # the two boards' commits were made a moment apart
            one, other = (re.sub(commit, "SHA", seen[t][what]) for t in (True, False))
            if one != other:
                at = next((i for i, (a, b) in enumerate(zip(one, other)) if a != b), min(len(one), len(other)))
                differ.append(f"{what}: ...{one[max(0, at - 70):at + 70]!r} and ...{other[max(0, at - 70):at + 70]!r}")
            check(NAME not in one and "review_trial" not in one, f"{what} names the trial")
        check(not differ, f"{len(differ)} differ with a trial:\n" + "\n".join(differ[:12]))
        for what, text in seen[True].items():
            if " reads trial" in what:
                check(text.startswith("2\n") and "invalid choice: 'trial'" in text, f"{what}: an unknown word: {text[-300:]}")
            elif what.endswith("reads --help"):
                check(text.startswith("0\n") and "trial" not in text.lower(), f"{what} offers it: {text[-300:]}")
            else:
                check("on trial" not in text.lower() and "trial-" not in text.lower(), f"{what} speaks of trials")
        marked = boards[True].sql("SELECT string_agg(ticket_id || ':' || by_hand, ',' ORDER BY ticket_id) FROM ticket_board.review_trial_tickets;")
        check(marked == "PGU-701:false,PGU-702:true", f"both tickets were on trial all along: {marked}")
        check(boards[False].sql("SELECT count(*) FROM ticket_board.review_trial_tickets;") == "0", "and none on the other board")
    finally:
        for board in boards.values():
            board.close()


if __name__ == "__main__":
    raise SystemExit(run("review_trial_unseen_test", sameness))
