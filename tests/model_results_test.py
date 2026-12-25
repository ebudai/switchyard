#!/usr/bin/env python3
"""SYRD-1101: how each model's finished tickets did.

* On a real board, tickets done by one model, on a fallback, switched in the middle, handed over, without a commit,
  cancelled, and with tokens nobody counted; every figure worked out by hand.
* Nobody but the Director reads it, over HTTP, in PostgreSQL, from the command line or in a ticket.
* The rules that need more tickets than that, on made-up facts; and the statistics, against published values.
"""

from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import schema_function_drift  # noqa: E402
from review_trial_board import Board, Repo, check, fixture, read_cli, run, write_cli_run  # noqa: E402
from scripts.ticket_board import complexity_usage, model_results, read_client  # noqa: E402

MIGRATION = ROOT / "scripts/ticket_board/migrations/pgu1106_syrd1101_model_results.sql"
OPUS, SONNET, NEON = "claude-opus-5-6", "claude-sonnet-5-6", "gemini-4-neon-high"
HOUR = 3600


def ask(board: Board, actor: str = "director", **payload) -> dict:
    fixture.TEST_WRITE_TOKEN = board.server.write_token
    try:
        return {"ok": fixture.post_json(board.base, "/api/tickets/actions/model_results", payload, caller=actor)}
    except AssertionError as exc:
        return {"refused": str(exc)}


def on_a_board(cluster, root: Path) -> None:
    repo = Repo(root / "results")
    board = Board(cluster, "results", repo)
    base, moved = repo.main
    try:
        names = [f"PGU-{n}" for n in range(11, 23)]
        A, B, C, D, E, F, G, H, I, J, K, L = names
        board.seed(*names)
        board.sql("INSERT INTO ticket_board.ticket_complexity (ticket_id, complexity, reason, set_by) SELECT id, 2, 'x', 'director' "
                  "FROM ticket_board.tickets; INSERT INTO ticket_board.ticket_complexity_history (ticket_id, complexity, reason, actor, source) "
                  "SELECT id, 2, 'x', 'director', 'director' FROM ticket_board.tickets;")
        board.sql("INSERT INTO ticket_board.listener_health (pid, connected_at, panes) VALUES (1, clock_timestamp(), "
                  "'{\"app\": {\"model\": \"claude-opus-5-6\"}, \"main\": {\"model\": \"claude-opus-5-6\"}}') "
                  "ON CONFLICT (singleton) DO UPDATE SET panes = EXCLUDED.panes;")

        def handed(ticket: str, role: str, runtime: str, model: str, *, effort: str = "high", session: str = "",
                   tokens: int | None = None, models: list | None = None, new: bool = True) -> None:
            # As the pane registers itself: a commit is recorded with what the role runs then.
            board.sql(f"UPDATE ticket_board.role_runtime_assignments SET runtime = '{runtime}' WHERE role = '{role}';")
            board.sql(f"SELECT ticket_board.note_ticket_role_session('{ticket}', '{role}', '{runtime}', '{model}', '{session}', NULL, NULL, "
                      f"'{effort}', 2, {str(new).lower()});", board.listener_url)
            board.sql("SELECT ticket_board.record_role_session_handed((SELECT max(id) FROM ticket_board.ticket_role_sessions "
                      f"WHERE ticket_id = '{ticket}' AND role = '{role}'), clock_timestamp(), '');", board.listener_url)
            number = board.sql(f"SELECT count(*) FROM ticket_board.ticket_role_sessions WHERE ticket_id = '{ticket}' AND role = '{role}';")
            if tokens is not None:
                board.sql(f"SELECT ticket_board.record_ticket_token_usage('{ticket}', '{role}', {number}, '', '{runtime}', '{model}', "
                          f"'{effort}', 2, '{session}', NULL, NULL, NULL, NULL, NULL, {tokens}, '', 'claude_jsonl', 5);", board.listener_url)
            if models is not None:
                board.sql(f"SELECT ticket_board.record_ticket_round_models('{ticket}', '{role}', {number}, "
                          f"'{json.dumps([{'model': m, 'effort': e} for m, e in models])}');", board.listener_url)

        def start(ticket: str, role: str) -> None:
            board.do(ticket, "route", "director", state="in_progress", assignee=role)

        def submit(ticket: str, role: str, number: int = 1, on: str = base) -> None:
            commit = repo.commit(f"{ticket}-{number}", on, {f"{ticket}.txt": f"{number} on {on}\n"})
            board.do(ticket, "submit_to_audit", role, commit_hash=commit)

        def audited(ticket: str, tokens: int | None = 1000) -> None:
            handed(ticket, "audit", "claude", OPUS, tokens=tokens)

        def kick(ticket: str, problems: int = 1, needed: int = 2) -> None:
            board.do(ticket, "audit_kick_back", "audit", reason="fix", problems=problems, review_effort="normal", needed_complexity=needed)

        def sign(ticket: str, needed: int = 2) -> None:
            board.do(ticket, "audit_sign_off", "audit", text="ok", problems=0, review_effort="normal", needed_complexity=needed)

        def close(ticket: str) -> None:
            commit = board.ticket(ticket)["commit_hash"]
            board.do(ticket, "mark_done", "director", **({"commit_hash": commit} if commit else {}))

        # A: Sonnet, passed first time, 500 tokens.
        start(A, "app"); handed(A, "app", "claude", SONNET, session="a", tokens=500); submit(A, "app"); audited(A); sign(A); close(A)  # noqa: E702
        # B: Sonnet. One problem, then only a rebase, then approved: two rounds on the work. Returned once, two problems missed.
        start(B, "app"); handed(B, "app", "claude", SONNET, session="b1", tokens=100); submit(B, "app"); audited(B); kick(B, needed=3)  # noqa: E702
        handed(B, "app", "claude", SONNET, session="b2", tokens=200); submit(B, "app", 2); audited(B); kick(B, problems=0)  # noqa: E702
        handed(B, "app", "claude", SONNET, session="b3", tokens=300); submit(B, "app", 3, moved); audited(B); sign(B)  # noqa: E702
        board.do(B, "director_kick_back", "director", reason="missed", missed_problems=2)
        handed(B, "app", "claude", SONNET, session="b4", tokens=400); submit(B, "app", 4, moved); audited(B); sign(B); close(B)  # noqa: E702
        # C: Sonnet, and nobody could count its tokens. The first look only wanted a rebase: still passed first time.
        start(C, "app"); handed(C, "app", "claude", SONNET); submit(C, "app"); audited(C, None); kick(C, problems=0)  # noqa: E702
        submit(C, "app", 2, moved); audited(C, None); sign(C); close(C)  # noqa: E702
        # D: handed to Sonnet, and the role fell back to Gemini in the middle.
        start(D, "app"); handed(D, "app", "claude", SONNET, session="d1", tokens=100)  # noqa: E702
        board.sql("INSERT INTO ticket_board.role_provider_fallbacks (role, fallback_index, primary_runtime, from_runtime, fallback_runtime, "
                  f"fallback_model, reason) VALUES ('app', 1, 'claude', 'claude', 'agy', '{NEON}', 'quota');")
        handed(D, "app", "agy", NEON, effort="", session="d2"); submit(D, "app"); audited(D); sign(D); close(D)  # noqa: E702
        # E: every round on the fallback. Gemini really did it all, so it is Gemini's.
        start(E, "app"); handed(E, "app", "agy", NEON, effort="", session="e"); submit(E, "app"); audited(E); sign(E); close(E)  # noqa: E702
        board.sql("UPDATE ticket_board.role_provider_fallbacks SET ended_at = clock_timestamp();")
        # F: raised by Audit, so the complexity switch gave the second round to Opus.
        start(F, "app"); handed(F, "app", "claude", SONNET, session="f1", tokens=100); submit(F, "app"); audited(F)  # noqa: E702
        board.do(F, "audit_kick_back", "audit", reason="hard", problems=2, review_effort="more", needed_complexity=3, raise_complexity=True,
                 raise_complexity_reason="subtle")
        handed(F, "app", "claude", OPUS, session="f2", tokens=100); submit(F, "app", 2); audited(F); sign(F, 3); close(F)  # noqa: E702
        # G: one conversation whose model was switched in the middle. The hand-over and the last model both say Opus.
        start(G, "app"); handed(G, "app", "claude", OPUS, session="g", tokens=100, models=[(SONNET, "high"), (OPUS, "high")])  # noqa: E702
        submit(G, "app"); audited(G); sign(G); close(G)  # noqa: E702
        # H: app began it with Sonnet, and main finished it with Opus.
        start(H, "app"); handed(H, "app", "claude", SONNET, session="h1", tokens=100)  # noqa: E702
        board.do(H, "reassign", "director", assignee="main", reason="load")
        handed(H, "main", "claude", OPUS, session="h2", tokens=100); submit(H, "main"); audited(H); sign(H); close(H)  # noqa: E702
        # I: raised by Audit, and the same model went on. It is judged at the level it was built at.
        start(I, "app"); handed(I, "app", "claude", SONNET, session="i1", tokens=700); submit(I, "app"); audited(I)  # noqa: E702
        board.do(I, "audit_kick_back", "audit", reason="hard", problems=2, review_effort="more", needed_complexity=3, raise_complexity=True,
                 raise_complexity_reason="subtle")
        handed(I, "app", "claude", SONNET, session="i2", tokens=100); submit(I, "app", 2); audited(I); sign(I, 3); close(I)  # noqa: E702
        # J: cancelled after work. K: finished without a commit.
        start(J, "app"); handed(J, "app", "claude", SONNET, session="j", tokens=9999); submit(J, "app"); audited(J); kick(J)  # noqa: E702
        board.do(J, "cancel", "director", reason="not needed")
        start(K, "app"); handed(K, "app", "claude", SONNET, session="k", tokens=9999)  # noqa: E702
        board.do(K, "submit_to_audit_without_commit", "app", reason="nothing to commit"); audited(K); sign(K); close(K)  # noqa: E702
        # L: on the included credits; it says what it used beside being free.
        start(L, "main"); handed(L, "main", "claude-sdk", OPUS, session="l", tokens=4000)  # noqa: E702
        board.sql(f"SELECT ticket_board.record_ticket_token_cost('{L}', 'main', 1, 1.25);", board.listener_url)
        submit(L, "main"); audited(L); sign(L); close(L)  # noqa: E702

        # Hours worked in each stay with an implementer, by when it was handed over: its end is where it really was, before Audit's verdict.
        for ticket, hours in ((A, [1]), (B, [2, 9, 9, 9]), (C, [4, None]), (I, [6, 9])):
            stays = board.sql(f"SELECT id FROM ticket_board.ticket_stage_periods WHERE ticket_id = '{ticket}' AND kind = 'implementation' ORDER BY id;").split()
            check(len(stays) == len(hours), (ticket, stays))
            for stay, worked in zip(stays, hours):
                board.sql("UPDATE ticket_board.ticket_stage_periods SET handed_at = "
                          + (f"left_at - interval '{worked} hours'" if worked else "NULL") + f" WHERE id = {stay};")


        answer = ask(board)
        result = answer["ok"]["report"]
        lines = {(line["level"], line["name"]): line for line in result["lines"]}
        sonnet, gemini, credits = f"{SONNET} high on claude", f"{NEON} on agy", f"{OPUS} high on claude-sdk"
        check(set(lines) == {(2, sonnet), (2, gemini), (2, credits)}, set(lines))
        mine = lines[(2, sonnet)]
        check(mine["ids"] == [A, B, C, I], mine["ids"])
        figures = {key: (f["value"], f["tickets"], f["not_known"]) for key, f in mine["figures"].items()}
        check(figures["first"] == (0.5, 4, 0), ("A and C; a rebase is not a failure", figures))
        check(figures["rounds"] == ((1 + 3 + 1 + 2) / 4, 4, 0), ("B: a problem, approved, and approved again after its return", figures))
        check(figures["sent_back"] == (0.25, 4, 0), figures)
        check(figures["seconds"] == (3 * HOUR, 4, 0), ("to the first submission only: 1, 2, 4 and 6 hours", figures))
        check(figures["tokens"] == (800, 3, 1), ("500, 1000 and 800; C's are unknown and left out, not zero", figures))
        check(figures["audit_tokens"] == (2000, 3, 1), figures)
        check(figures["credits_usd"] == (None, 0, 4), figures)
        check(mine["ratings"] == {"fit": 3, "too_low": 1}, ("I's rating was too low, though Audit then raised it", mine["ratings"]))
        check(mine["auditors"] == {OPUS: 4} and mine["paid_by"] == "plan" and not mine["enough"], mine)
        check(lines[(2, gemini)]["ids"] == [E] and lines[(2, gemini)]["on_fallback"] == 1, lines[(2, gemini)])
        check(lines[(2, gemini)]["figures"]["tokens"] == {"value": None, "tickets": 0, "not_known": 1, "enough": False}, "agy counts none")
        free = lines[(2, credits)]
        check((free["paid_by"], free["figures"]["tokens"]["value"], free["figures"]["credits_usd"]["value"])
              == ("included API credits (free while they last)", 4000, 1.25), free)
        check({t["id"]: t["by"] for t in result["several_models"]} == {
            D: [sonnet, gemini], F: [sonnet, f"{OPUS} high on claude"], G: [sonnet, f"{OPUS} high on claude"],
            H: [sonnet, f"{OPUS} high on claude"]}, result["several_models"])
        check(result["left_out"] == {"no_session": 0, "cancelled": 1, "no_commit": 1}, result["left_out"])
        reviewer, = result["reviewers"]
        check((reviewer["auditors"], reviewer["tickets"], reviewer["missed"]["value"], reviewer["missed"]["tickets"]) == (OPUS, 10, 2, 1), reviewer)
        check(result["compared"]["tested"] == [] and result["compared"]["too_few"], "nothing is compared on this few")

        text = model_results.describe(result)
        for words in (f"{sonnet}: 4 tickets; too few to judge (10 are needed)", "50% of 4; too few to judge",
                      "800 of 3, 1 not known and left out; too few to judge", "not known (1 left out)", "$1.25 of 1",
                      "included API credits (free while they last)", "Fisher's exact test", "Holm's correction",
                      f"{D}, complexity 2: {sonnet}, {gemini}", "Left out: 1 cancelled, 1 finished without a commit",
                      f"{OPUS}: 10 tickets", "2 problems found afterwards in 1 that came back", "Audited by"):
            check(words in text, (words, text))

        # Nobody else: the operation, the function, the command, and nothing of it in a ticket.
        others = ("main", "app", "ops", "audit", "inspector", "user")
        for role in others:
            answer = ask(board, role)
            check("cannot call model_results" in answer.get("refused", ""), (role, answer))
            said = board.as_role_sql(role, "SELECT ticket_board.model_results_facts();")
            check("cannot call model_results" in str(said) or "permission denied" in str(said), (role, said))
            check("invalid choice: 'model-results'" in read_cli(board, "model-results", role=role), role)
            check("model-results" not in read_cli(board, "--help", role=role), role)
        for role in ("director", '"user"', *others[:5], "ticket_board_listener"):
            try:
                found = fixture.psql(board.admin, f"SET ROLE {role}; SELECT ticket_board.model_results_facts();")
            except Exception as exc:
                found = str(exc) + str(getattr(exc, "stderr", ""))
            check("permission denied" in found, (role, found[:300]))
        try:
            found = fixture.psql(board.admin, "SET ROLE ticket_board_service; SELECT ticket_board.record_ticket_round_models('PGU-11', 'app', 1, '[]');")
        except Exception as exc:
            found = str(exc) + str(getattr(exc, "stderr", ""))
        check("permission denied" in found, ("only the listener names a round's models", found[:300]))
        check('"models"' not in board.get(f"/api/tickets/{G}").decode(), "nor does the ticket say")
        for wrong in ({"do": "report"}, {"name": "x"}):
            check("takes no ticket and no fields" in ask(board, **wrong).get("refused", ""), wrong)

        with mock.patch.dict(os.environ, {"TICKET_BOARD_WRITE_TOKEN": board.server.write_token}), \
                mock.patch.object(read_client, "DEFAULT_BOARD_URL", "http://elsewhere.invalid"), \
                mock.patch("scripts.ticket_board.write_client.DEFAULT_WRITE_TOKEN", board.server.write_token):
            check(text in read_cli(board, "model-results", role="director"), read_cli(board, "model-results", role="director"))
            check(json.loads(read_cli(board, "model-results", "--json", role="director").split("\n", 1)[1]) == result, "and as JSON")
        # B as a ticket from before the measuring: its stages are read from the notices the board really queued and sent.
        board.sql(f"INSERT INTO ticket_board.ticket_measure_past (ticket_id, reviews) VALUES ('{B}', 4), ('{A}', NULL); "
                  "INSERT INTO ticket_board.notification_trace (ts, ticket_id, target_role, kind, event, ticket_state_at_event, "
                  f"ticket_assignee_at_event) SELECT min(ts) - interval '90 seconds', '{B}', 'app', 'transition', 'send', 'in_progress', 'app' "
                  "FROM ticket_board.notification_trace WHERE event = 'enqueue' AND kind = 'transition' "
                  f"AND ticket_id = '{B}' AND detail->'payload'->>'new_state' = 'audit';")
        before = ask(board)["ok"]["report"]
        old = before["figures"][B]
        check((old["first"], old["rounds"], old["sent_back"], old["missed"], old["measured"], round(old["seconds"] or 0))
              == (False, 4, 1, None, False, 90), ("a rebase cannot be told apart there", old))
        check([t["why"] for t in before["model_not_known"] if t["id"] == A] == ["the board's record of its stages is not whole"], before["model_not_known"])
        check("trial-start" in write_cli_run(["--help"], "director")[1], "the trials are still there")
    finally:
        board.close()


def two_conversations(cluster, root: Path) -> None:
    """A pane restarted in the middle of a round goes on in another conversation, and each is named (Audit, round 1)."""
    from datetime import timedelta
    import ticket_usage_counted_test as counted

    desk, store = counted.Desk(cluster, "two", root / "home"), root / "store"
    board = desk.board

    def named(ticket: str) -> tuple:
        row = json.loads(board.sql("SELECT json_build_object('source', usage_source, 'models', models, 'tokens', total_tokens) "
                                   f"FROM ticket_board.ticket_token_usage WHERE ticket_id = '{ticket}';"))
        return row["source"], None if row["models"] is None else [m["model"] for m in row["models"]], row["tokens"]

    try:
        (store / "roles" / "main").mkdir(parents=True)
        counted.registered(desk, "main", store)
        begin = counted.now() - timedelta(minutes=40)
        after = lambda minutes: begin + timedelta(minutes=minutes)  # noqa: E731
        ticket = counted.new_ticket(board, "Restarted", assignee="main")
        desk.past(ticket, "main", "one", begin)
        counted.history(store, "main", ("one", begin + timedelta(seconds=5)))
        desk.transcript("one", counted.said(after(1), "a", model=SONNET))
        desk.look()
        check(named(ticket)[:2] == ("claude_jsonl", [SONNET]), named(ticket))
        counted.history(store, "main", ("two", after(5)))
        desk.transcript("two", counted.said(after(6), "b", model=OPUS))
        desk.look()
        check(named(ticket) == ("partial", [SONNET, OPUS], None), ("the restart is seen", named(ticket)))
        # It goes on: the second conversation changes its model, and nothing else is looked at again.
        desk.transcript("two", counted.said(after(6), "b", model=OPUS), counted.said(after(9), "c", model="claude-haiku-5-5"))
        desk.look()
        check(named(ticket) == ("partial", [SONNET, OPUS, "claude-haiku-5-5"], None), ("and followed", named(ticket)))
        # A listener that starts now names the rounds marked before it could, once they are over.
        board.sql(f"UPDATE ticket_board.ticket_token_usage SET models = NULL WHERE ticket_id = '{ticket}'; SET session_replication_role = replica; "
                  f"UPDATE ticket_board.tickets SET state = 'done', commit_hash = 'abc1234' WHERE id = '{ticket}'; "
                  "UPDATE ticket_board.ticket_role_sessions SET updated_at = clock_timestamp() - interval '3 days';")
        desk.listener._complexity_usage_state = {"last_run": None, "cache": {}}
        desk.look()
        check(named(ticket) == ("partial", [SONNET, OPUS, "claude-haiku-5-5"], None), ("a finished round", named(ticket)))
        import psycopg
        with psycopg.connect(board.listener_url, autocommit=True) as conn:
            check(complexity_usage._rounds(conn, past_but=set()) == [], "named, so not looked for at every start")
            rec = {"ticket_id": ticket, "role": "main", "round_no": 1, "stage": "", "runtime": "claude"}
            check(complexity_usage._record_partial(desk.listener, conn, rec, "one", None) and named(ticket) == ("partial", None, None),
                  ("marked while its models cannot be read: what was named before was only a part", named(ticket)))
        # The first conversation's transcript is gone: whatever the second one says, the round's models are not known.
        complexity_usage.find_session_transcript("claude", "one", home=root / "home").unlink()
        board.sql(f"UPDATE ticket_board.ticket_token_usage SET models = NULL WHERE ticket_id = '{ticket}';")
        desk.listener._complexity_usage_state = {"last_run": None, "cache": {}}
        desk.look()
        check(named(ticket) == ("partial", None, None), ("only one of its conversations can be read", named(ticket)))
        facts = json.loads(board.sql("SET ROLE ticket_board_service; SELECT set_config('ticket_board.caller_role', 'director', false); "
                                     "SELECT ticket_board.model_results_facts()::text;").splitlines()[-1])
        check([t["id"] for t in model_results.report(facts)["model_not_known"]] == [ticket], "so nobody is credited with the ticket")
    finally:
        board.close()


def with_the_publisher(cluster, root: Path) -> None:
    """A workflow like the live one: the Publisher takes over from Audit, and the Director accepts before Final Sign-Off."""
    import publisher_board_test as publishing

    bench = publishing.Bench(cluster, "published", root)
    board, world = bench.board, bench.world

    def do(ticket: str, action: str, actor: str, **payload) -> None:
        answer = board.act(ticket, action, actor, **payload)
        check("ok" in answer, (ticket, action, answer))

    def handed(ticket: str, role: str, model: str) -> None:
        board.sql(f"SELECT ticket_board.note_ticket_role_session('{ticket}', '{role}', 'claude', '{model}', '', NULL, NULL, 'high', 2, true);",
                  board.listener_url)
        board.sql("SELECT ticket_board.record_role_session_handed((SELECT max(id) FROM ticket_board.ticket_role_sessions "
                  f"WHERE ticket_id = '{ticket}' AND role = '{role}'), clock_timestamp(), '');", board.listener_url)

    def start(ticket: str) -> None:
        do(ticket, "route", "director", state="in_progress", assignee="app")
        handed(ticket, "app", SONNET)

    def submit(ticket: str, number: int = 1) -> None:
        commit = world.commit([world.main()], {f"{ticket}.txt": f"{number}\n"}, ticket)
        world.publish(f"roles/app/{ticket.lower()}", commit)
        do(ticket, "submit_to_audit", "app", commit_hash=commit)
        handed(ticket, "audit", OPUS)

    def sign(ticket: str) -> None:
        do(ticket, "audit_sign_off", "audit", problems=0, review_effort="normal", needed_complexity=2)

    def published(ticket: str, outcome: str = "published") -> None:
        check(bench.publish(ticket)["outcome"] == outcome, (ticket, outcome))

    def close(ticket: str) -> None:
        do(ticket, "mark_done", "director", commit_hash=publishing.row(board, ticket)["commit"])

    try:
        plain, rebased, put_off, refused, returned, both, followed = names = [f"PGU-{n}" for n in range(501, 508)]
        for ticket in names:
            fixture.seed_postgres_ticket(board.admin, ticket, title=ticket, state="analysis", assignee="director")
        do(returned, "set_workflow_flags", "director", needs_user_signoff=True)
        start(plain); submit(plain); sign(plain); published(plain); close(plain)  # noqa: E702
        # Approved, but main had changed its file: returned by the Publisher, rebased, and approved again.
        start(rebased); submit(rebased); sign(rebased)  # noqa: E702
        bench.settle = lambda: None
        bench.integrate({f"{rebased}.txt": "x\n"})
        published(rebased, "returned"); handed(rebased, "app", SONNET); submit(rebased, 2); sign(rebased); published(rebased); close(rebased)  # noqa: E702
        # The same, and then returned by the Director too: that one is a return, and what follows it a round.
        start(both); submit(both); sign(both); bench.integrate({f"{both}.txt": "x\n"})  # noqa: E702
        published(both, "returned"); handed(both, "app", SONNET); submit(both, 2); sign(both); published(both)  # noqa: E702
        do(both, "director_kick_back", "director", reason="it does not work", missed_problems=2)
        handed(both, "app", SONNET); submit(both, 3); sign(both); published(both); close(both)  # noqa: E702
        # Main had only gone on: the Publisher moved it (SYRD-1137), and nothing came back.
        start(followed); submit(followed); sign(followed); bench.integrate({"other.txt": "x\n"}); published(followed); close(followed)  # noqa: E702
        # Put off by the Director while Audit had it and had said nothing.
        start(put_off); submit(put_off); do(put_off, "defer", "director")  # noqa: E702
        do(put_off, "route", "director", state="analysis", assignee="director")
        start(put_off); submit(put_off, 2); sign(put_off); published(put_off); close(put_off)  # noqa: E702
        # Kicked back, then approved.
        start(refused); submit(refused)  # noqa: E702
        do(refused, "audit_kick_back", "audit", reason="fix", problems=2, review_effort="normal", needed_complexity=2)
        handed(refused, "app", SONNET); submit(refused, 2); sign(refused); published(refused); close(refused)  # noqa: E702
        # Approved and published, and returned by the Director before the User saw it: nobody is asked for a number.
        start(returned); submit(returned); sign(returned); published(returned)  # noqa: E702
        do(returned, "director_dat_kick_back", "director", reason="it does not work")
        handed(returned, "app", SONNET); submit(returned, 2); sign(returned); published(returned)  # noqa: E702
        board.sql(f"SET session_replication_role = replica; UPDATE ticket_board.tickets SET state = 'done' WHERE id = '{returned}';")

        def figures() -> dict[str, tuple]:
            report = ask(board)["ok"]["report"]
            check([(line["name"], line["ids"]) for line in report["lines"]] == [(f"{SONNET} high on claude", names)], report["lines"])
            return {t: tuple(report["figures"][t][k] for k in ("first", "rounds", "sent_back", "missed")) for t in names}

        expected = {plain: (True, 1, 0, None), rebased: (True, 1, 0, None), put_off: (True, 1, 0, None), refused: (False, 2, 0, None),
                    returned: (True, 2, 1, None), both: (True, 2, 1, 2), followed: (True, 1, 0, None)}
        for ticket, seen in figures().items():
            check(seen == expected[ticket], (ticket, seen, expected[ticket]))
        text = model_results.describe(ask(board)["ok"]["report"])
        check(f"{OPUS}: 7 tickets; sent back after sign-off 29% of 7; too few to judge; 2 problems found afterwards in 1 that came back, "
              "1 not known and left out" in text, text)

        # The same tickets as they are known from before the measuring. No notice says that Audit approved any of them.
        moved = board.sql("SELECT count(*) FROM ticket_board.notification_trace WHERE event = 'enqueue' AND detail->'payload'->>'new_state' = 'publication';")
        check(moved == "0", f"the board queues no notice to the Publisher: {moved}")
        board.sql("INSERT INTO ticket_board.ticket_measure_past (ticket_id, reviews) SELECT id, 1 FROM ticket_board.tickets WHERE state = 'done';")
        for ticket, seen in figures().items():
            wanted = (None, None, None, None) if ticket == put_off else (*expected[ticket][:3], None)  # Audit had it twice and spoke once
            check(seen == wanted, ("from before the measuring", ticket, seen, wanted))
    finally:
        bench.close()


# Made-up facts.

def round_(role: str = "app", model: str = SONNET, *, runtime: str = "claude", effort: str = "high", at: float = 10.0, **more) -> dict:
    return {"role": role, "audits": role == "audit", "runtime": runtime, "model": model, "effort": effort, "family": "claude",
            "fallback": False, "at": at, "commit_only": False, "partial": False, "models": None, "calls": 3, "counted_model": model,
            "counted_effort": effort, "tokens": 100, "cost_usd": None, **more}


def fact(number: int, *rounds: dict, looks: int = 1, level: int | None = 2, day: float = 0, auditor: str = OPUS, **more) -> dict:
    """A measured ticket: worked 10 to 20, then `looks` looks by Audit, all but the last a kick-back."""
    stays, at = [], 10.0
    for look in range(looks):
        stays += [{"kind": "implementation", "role": "app", "handed": at, "left": at + 10, "to": "review"},
                  {"kind": "review", "role": "audit", "handed": at + 10, "left": at + 20,
                   "to": "final" if look == looks - 1 else "implementation"}]
        at += 20
    answers = [verdict(30.0 + 20 * n, "audit_kick_back", 1) for n in range(looks - 1)] + ([verdict(10.0 + 20 * looks)] if looks else [])
    return {"id": f"PGU-{number}", "commit": True, "done_at": 100.0 + day * 86400, "level": level, "ratings": [],
            "rounds": [*(rounds or (round_(),)), round_("audit", auditor, at=20.0)], "stays": stays, "answers": answers,
            "measured": True, "publisher_returns": [], "history": None, **more}


def verdict(at: float, action: str = "audit_sign_off", problems: int | None = 0, **more) -> dict:
    return {"action": action, "at": at, "problems": problems, "missed": None, "base": "b", **more}


def aged(ticket: dict, moves: list[dict], **more) -> dict:
    """The same ticket from before the measuring: the verdicts Audit gave with its judgement of the rating, and the notices."""
    return {**ticket, "measured": False, "stays": [], "answers": [], "history": {"moves": moves, "handed": [{"at": 10.0, "role": "app"}]},
            "ratings": [{"rated": 2, "verdict": "fit", "action": a["action"], "at": a["at"]} for a in ticket["answers"]], **more}


def notices(ticket: dict) -> list[dict]:
    """What the board tells of its moves where the Publisher takes over from Audit: not the approval."""
    return [{"at": s["left"], "from": s["kind"], "to": s["to"]} for s in ticket["stays"] if s["to"] != "final"]


def results(*tickets: dict) -> dict:
    return model_results.report({"tickets": list(tickets), "finished": len(tickets) + 5, "cancelled": 0})


def who_built_it(_cluster, _root: Path) -> None:
    def built(*rounds: dict, **more) -> tuple[list[str], str]:
        one = model_results.read(fact(1, *rounds, **more))
        return [model_results.name(c) for c in one["by"]], one["unknown"]

    sonnet, opus = f"{SONNET} high on claude", f"{OPUS} high on claude"
    answered = [{"model": SONNET, "effort": "high"}]
    commit = {"effort": "", "commit_only": True, "calls": None, "tokens": None, "counted_model": None, "counted_effort": None}
    for rounds, expected, why in (
        ((round_(), round_()), [sonnet], "two rounds by one"),
        ((round_(model=OPUS, counted_model=SONNET),), [sonnet], "what answered, not what was configured"),
        ((round_(model=OPUS, calls=None, counted_model=SONNET),), [opus], "a count that was never made proves nothing"),
        ((round_(models=[{"model": SONNET, "effort": "high"}, {"model": SONNET, "effort": "max"}]),), [sonnet, f"{SONNET} max on claude"], "another effort"),
        ((round_(models=answered), round_(model=OPUS, **commit)), [sonnet], "a row the commit added to a round, naming the pane's older model"),
        ((round_(), round_(model=OPUS, **commit)), [sonnet, f"{OPUS} (effort not recorded) on claude"],
         "nothing says who answered, and the commit names another model: it may have taken over"),
        ((round_(models=answered), round_(runtime="agy", model=NEON, **{**commit, "family": "gemini"})), [sonnet, f"{NEON} on agy"], "but not one of another CLI"),
        ((round_(runtime="agy", model=NEON, calls=0), round_()), [sonnet], "handed over, and no model was ever called"),
        ((round_(model=f"{OPUS}[1m]", counted_model=f"{OPUS}[1m]"),), [opus], "a context size is no other model"),
        ((round_(), round_(role="main")), [sonnet], "two roles, one model"),
        ((round_(), round_(effort="", counted_effort="")), [f"{SONNET} (effort not recorded) on claude"], "one round's effort is not known"),
        ((round_(runtime="agy", model="gemini-4-neon-low", effort="high", counted_model="", counted_effort="", calls=None),),
         ["gemini-4-neon-low on agy"], "agy's effort is in the model's name"),
        ((round_(runtime="agy", model="gemini-4-neon-xhigh", effort="", counted_model="", counted_effort="", calls=None),),
         ["gemini-4-neon-xhigh on agy"], "each of agy's efforts is known"),
    ):
        check(built(*rounds) == (expected, ""), (why, built(*rounds)))
    check(built(round_(model="", counted_model="", calls=None))[1] == "no model is recorded for one of its rounds", "no model")
    check(built(round_(at=500.0))[1] == "its first work was before the board recorded models", "the first round has no row")
    check(built(round_(at=80.0))[1] == "", "a row written with the commit that ends the round")
    stays = fact(1)["stays"]
    other = [{**stays[0], "role": "main", "to": "implementation"}, *stays]
    check(built(stays=other)[1] == "no model is recorded for main, who worked on it", "a hand-over with no session")
    check(built(stays=[{**other[0], "handed": None}, *stays]) == ([sonnet], ""), "one who was never handed it did not work")
    halves = {"partial": True, "calls": None, "tokens": None}
    check(built(round_(), round_(**halves))[1] == "one of its rounds went on in a second conversation, and its models could not be read",
          "a pane restarted in the middle of a round")
    check(built(round_(**halves, models=[{"model": SONNET, "effort": "high"}, {"model": OPUS, "effort": "high"}])) == ([sonnet, opus], ""),
          "both conversations are named")
    check(built(round_(**halves, models=[{"model": SONNET, "effort": "high"}])) == ([sonnet], ""), "and both are the same model's")
    check(results(fact(1, round_(), round_(model=OPUS)))["lines"] == [], "built by two: nobody's")
    left = results(fact(1), fact(2, commit=False))
    check(left["left_out"] == {"no_session": 5, "cancelled": 0, "no_commit": 1} and left["lines"][0]["tickets"] == 1, left["left_out"])


def what_happened(_cluster, _root: Path) -> None:
    read = model_results.read
    tokens = read(fact(1, round_(), round_(tokens=None)))
    check(tokens["tokens"] is None, "a part of a ticket's tokens is not its tokens")
    check(read(fact(1, round_(tokens=0), round_()))["tokens"] == 100, "a zero that was counted is a number")
    one = fact(1)
    check(read({**one, "answers": []})["first"] is None and read({**one, "answers": []})["rounds"] is None, "no verdict: not known")
    check(read({**one, "answers": []})["sent_back"] is None, "nor can it have come back after a sign-off")
    papers = verdict(25, "audit_documentation_kick_back", 2)
    kept = read({**one, "answers": [papers, *one["answers"]]})
    check((kept["first"], kept["rounds"]) == (True, 1), ("a kick-back for documentation is not the work's", kept))
    waited = [{**one["stays"][0], "role": "main", "handed": None, "to": "implementation"}, *one["stays"]]
    check(read({**one, "stays": waited})["seconds"] == 10, "waiting in another owner's queue is no work, and hides none")
    halves = {**one, "rounds": [one["rounds"][0], {**one["rounds"][1], "partial": True, "calls": None}]}
    check(read(halves)["auditors"] == [OPUS, "not recorded"], "an Audit round that went on in a second conversation")
    late = {**one, "rounds": [one["rounds"][0], round_("audit", OPUS, at=500.0)]}
    check((read(late)["auditors"], read(late)["audit_tokens"]) == ([OPUS, "not recorded"] if OPUS < "not" else [], None), read(late))

    # What came back after a sign-off, and who sent it. Signed off at 30; worked again 40 to 50; Audit's next verdict at 60.
    stay = lambda kind, entered, to: {"kind": kind, "role": "app", "handed": entered, "left": entered + 10, "to": to}  # noqa: E731
    again = [stay("implementation", 40, "review"), stay("review", 50, "final")]

    def back(*between: dict, answers=(), last=("audit_sign_off", 0), **more) -> tuple:
        seen = read({**one, "stays": [*one["stays"], *between, *again], "answers": [*one["answers"], *answers, verdict(60, *last)], **more})
        return seen["first"], seen["rounds"], seen["sent_back"], seen["missed"]

    final = stay("final", 30, "implementation")
    told = {"action": "director_kick_back", "at": 40, "problems": None, "missed": 2, "base": None}
    check(back(final) == (True, 2, 1, None), ("returned, and nobody said how many were missed", back(final)))
    check(back(final, answers=[told]) == (True, 2, 1, 2), ("returned, with its number", back(final, answers=[told])))
    check(back() == (True, 2, 1, None), ("by the User, or by the Director before Final Sign-Off: nobody is asked, so it is no zero", back()))
    check(back(publisher_returns=[40.1]) == (True, 1, 0, None), ("the Publisher's return is nobody's, nor is its approval a look at the work",
                                                              back(publisher_returns=[40.1])))
    check(back(publisher_returns=[40.1], last=("audit_kick_back", 3)) == (True, 2, 0, None), "unless Audit then found something")
    check(back(publisher_returns=[5.0, 70.0]) == (True, 2, 1, None), "the Publisher's return of another time")
    never = read({**one, "stays": [*one["stays"], stay("implementation", 40, "final")]})
    check((never["rounds"], never["sent_back"]) == (1, 1), ("worked again, and closed without another look", never))
    check(read(one)["missed"] is None and read(one)["sent_back"] == 0, "never sent back: nobody counted what is wrong with it")
    check(read(fact(1, looks=3))["sent_back"] == 0, "Audit's own kick-backs are not a return after its sign-off")
    looked = [verdict(30), verdict(60, "audit_kick_back", 1), verdict(90)]
    asked = [*one["stays"], {**stay("review", 50, "implementation"), "left": 59.9}, {**stay("implementation", 59.9, "review"), "left": 80}, stay("review", 80, "final")]
    check(read({**one, "stays": asked, "answers": looked})["sent_back"] == 0, "Audit looked again by itself: its kick-back is no return by others")
    off = [one["stays"][0], {**stay("review", 20, "stage:draft"), "left": 25}, *again]
    check((lambda s: (s["first"], s["rounds"], s["sent_back"]))(read({**one, "stays": off, "answers": [verdict(60)]})) == (True, 1, 0),
          "taken from Audit before it had said anything")
    docs = [{**one["stays"][1], "to": "documentation"}, *again]
    check(read({**one, "stays": [one["stays"][0], *docs], "answers": [papers, verdict(60)]})["sent_back"] == 0, "nor is one for documentation")
    rows = results({**one, "id": "PGU-9"}, {**one, "stays": [*one["stays"], final, *again], "answers": [*one["answers"], told, verdict(60)]},
                   {**one, "id": "PGU-8", "stays": [*one["stays"], *again], "answers": [*one["answers"], verdict(60)]})["reviewers"]
    check((rows[0]["came_back"], rows[0]["missed"]["value"], rows[0]["missed"]["tickets"], rows[0]["missed"]["not_known"]) == (2, 2, 1, 1),
          ("the one that did not come back is no zero", rows))
    check("0 problems" not in model_results.describe(results(one)) and "none is known to have come back" in model_results.describe(results(one)), "none did")
    paused = [{**one["stays"][0], "to": "stage:system"}, {**again[0], "left": 45}, again[1]]
    check(read({**one, "stays": paused})["seconds"] == 15, "taken back to triage and given again: both stays, until it is handed in")
    never = [{**one["stays"][0], "handed": None}, one["stays"][1]]
    check(read({**one, "stays": never})["seconds"] is None, "no hand-over recorded: how long is not known, and not zero")
    rated = lambda *given: read({**one, "ratings": [{"rated": r, "verdict": v} for r, v in given]})["rating"]  # noqa: E731
    check(rated((2, "too_low"), (3, "fit")) == "too_low" and rated((2, "too_low"), (2, "fit")) == "fit" and rated((3, "fit")) is None, "of this level")

    # A ticket from before the measuring: Audit's own verdict rows, and the board's record of its notices.
    move = lambda at, where, to: {"at": at, "from": where, "to": to}  # noqa: E731
    once = aged(one, [move(5, "stage:system", "implementation"), move(20, "implementation", "review"), move(31, "stage:system", "stage:review")])
    figures = lambda ticket: tuple(read(ticket)[k] for k in ("first", "rounds", "sent_back", "missed", "seconds", "unknown"))  # noqa: E731
    check(figures(once) == (True, 1, 0, None, 10, ""), ("approved, though no notice says so", figures(once)))
    check((read(once)["auditors"], read(once)["audit_tokens"]) == ([OPUS], 100), ("and its auditor is as well known as a kick-back's", read(once)))
    unseen = {**once, "rounds": [once["rounds"][0], round_("audit", OPUS, at=500.0)]}
    check(read(unseen)["auditors"] == [OPUS, "not recorded"], "unless Audit's first look was before its sessions were recorded")
    rough = [verdict(30, "audit_kick_back", 1), verdict(50), verdict(80)]
    moves = [move(20, "implementation", "review"), move(30, "review", "implementation"), move(40, "implementation", "review"),
             move(60, "stage:review", "implementation"), move(70, "implementation", "review")]
    past = aged({**one, "answers": rough}, moves)
    check(figures(past) == (False, 3, 1, None, 10, ""), figures(past))
    check(figures({**once, "history": {**once["history"], "moves": [*once["history"]["moves"], move(60, "stage:review", "implementation")]}})[2] == 1,
          "returned, and closed without another look: no notice says it was closed")
    check(figures(aged({**one, "answers": rough}, [m for m in moves if m["at"] != 60]))[2] == 1, "its implementer was busy, so no notice of the return")
    check(figures({**past, "publisher_returns": [60.1]})[:3] == (False, 2, 0), ("returned by the Publisher", figures({**past, "publisher_returns": [60.1]})))
    for ticket, why in ((aged({**one, "answers": rough[1:]}, moves), "a verdict without a judgement of the rating"),
                        (aged({**one, "answers": []}, moves[:1]), "none at all")):
        check(figures(ticket) == (None, None, None, None, 10, ""), (why, "every figure of them is left out, passed or not", figures(ticket)))
    papered = [*moves[:1], move(25, "review", "documentation"), move(27, "documentation", "review")]
    check(figures(aged(one, papered))[:3] == (True, 1, 0), "a kick-back for documentation has no judgement of the rating")
    check(read({**past, "history": None})["first"] is None and read({**past, "history": None})["unknown"], "no record at all")
    silent = {**past, "history": {"moves": moves, "handed": [{"at": 8, "role": "main"}, {"at": 31, "role": "app"}]}}
    check(read(silent)["unknown"] == "no model is recorded for main, who worked on it", read(silent))
    check(results(past)["lines"][0]["before_measuring"] == 1, "and it is said how many these are")


def the_statistics(_cluster, _root: Path) -> None:
    near = lambda a, b, by=1e-4: abs(a - b) < by  # noqa: E731
    # Fisher's tea tasting, two-sided, and R's fisher.test on Job's convictions of twins (2/15 and 10/13).
    check(near(model_results.exact_test([(3, 4, 1, 4)]), 34 / 70), "tea")
    check(near(model_results.exact_test([(2, 17, 10, 13)]), 0.0005367, 1e-6), model_results.exact_test([(2, 17, 10, 13)]))
    check(model_results.exact_test([(5, 5, 7, 7)]) == 1.0, "everything passed: no spread is no certainty")
    # Two strata, each pointing the same way: worked out as the convolution of two hypergeometric distributions.
    check(near(model_results.exact_test([(4, 4, 0, 4), (4, 4, 0, 4)]), 2 / 70 ** 2, 1e-9), "strata add up")
    # The whole difference is between the auditors: within each, the models are the same.
    check(model_results.exact_test([(9, 9, 1, 1), (0, 1, 0, 9)]) == 1.0, "a stricter auditor is no difference between the models")
    check(model_results.rank_test([([1.0] * 10, [1.0] * 10)]) == 1.0, "no spread")
    ranks = model_results.rank_test([(list(map(float, range(10))), list(map(float, range(10, 20))))])
    check(near(ranks, math.erfc((50 / math.sqrt(175)) / math.sqrt(2)), 1e-9), ranks)

    def side(start: int, count: int, passed: int, model: str, **more) -> list[dict]:
        return [fact(start + n, round_(model=model), looks=1 if n < passed else 2, **more) for n in range(count)]

    def compared(*tickets: dict) -> dict[str, dict]:
        return {row["figure"]: row for row in results(*tickets)["compared"]["tested"]}

    clear = compared(*side(100, 12, 12, OPUS), *side(200, 12, 1, SONNET))
    check(clear["first"]["different"] and clear["first"]["values"] == [1.0, 1 / 12], clear["first"])
    text = model_results.describe(results(*side(100, 12, 12, OPUS), *side(200, 12, 1, SONNET)))
    check(f"passed Audit first time: {OPUS} high on claude 100% of 12 against {SONNET} high on claude 8% of 12 (p = 0.000)" in text, text)
    alike = compared(*side(100, 12, 8, OPUS), *side(200, 12, 6, SONNET))
    check(set(alike) == {"first", "rounds", "seconds", "tokens", "audit_tokens"} and not any(r["different"] for r in alike.values()), alike)
    check("0 differ by more than chance" in model_results.describe(results(*side(100, 12, 8, OPUS), *side(200, 12, 6, SONNET))), "and it says so")
    check(compared(*side(100, 12, 12, OPUS), *side(200, 9, 0, SONNET)) == {}, "nine are too few, however different they look")
    check(compared(*side(100, 12, 12, OPUS), *side(200, 12, 0, SONNET, level=3)) == {}, "another level is not compared")
    check(compared(*side(100, 12, 12, OPUS), *side(200, 12, 0, SONNET, auditor=SONNET)) == {}, "nor what another model audited")
    check(compared(*side(100, 12, 12, OPUS), *side(200, 12, 0, SONNET, day=40)) == {}, "nor another period")
    check("first" in compared(*side(100, 12, 12, OPUS), *side(200, 12, 0, SONNET, day=10)), "ten days apart is the same period")
    unknown = [{**t, "rounds": t["rounds"][:1]} for t in side(200, 12, 0, SONNET)]
    nobody = [{**t, "rounds": t["rounds"][:1]} for t in side(100, 12, 12, OPUS)]
    check(compared(*nobody, *unknown) == {}, "two auditors nobody recorded are not known to be the same one")
    older = [aged(t, notices(t)) for t in side(200, 12, 0, SONNET)]
    mixed = results(*(aged(t, notices(t)) for t in side(200, 12, 6, SONNET)))["lines"][0]["figures"]["first"]
    check((mixed["value"], mixed["tickets"]) == (0.5, 12), ("older tickets that passed count as those that did not", mixed))
    check(len(results(*older)["lines"]) == 1 and compared(*side(100, 12, 12, OPUS), *older) == {},
          "nor one whose rebases could not be told apart with one whose could")
    blind = [{**t, "rounds": [round_(tokens=None), t["rounds"][1]]} for t in side(200, 12, 6, SONNET)]
    check("tokens" not in compared(*side(100, 12, 8, OPUS), *blind), "unknown tokens are not compared as zeros")
    foreign = [{**t, "rounds": [round_(model=NEON, runtime="agy", family="gemini"), t["rounds"][1]]} for t in side(200, 12, 6, SONNET)]
    check(set(compared(*side(100, 12, 8, OPUS), *foreign)) == {"first", "rounds", "seconds", "audit_tokens"}, "each family counts tokens its own way")
    # p = 0.037 alone; with every other comparison made beside it, chance explains it.
    once = compared(*side(100, 12, 11, OPUS), *side(200, 12, 6, SONNET))["first"]
    check(once["p"] < 0.07 and once["p_all"] > once["p"] and not once["different"], once)
    many = [r for r in results(*side(100, 14, 13, OPUS), *side(200, 14, 7, SONNET))["compared"]["tested"] if r["figure"] == "first"]
    check(many[0]["p"] < 0.05 < many[0]["p_all"] and not many[0]["different"], many)
    ten = results(*side(100, 10, 9, OPUS))["lines"][0]
    nine = results(*side(100, 9, 9, OPUS))["lines"][0]
    check(ten["enough"] and ten["figures"]["first"]["enough"] and not nine["enough"], "ten are enough, nine are not")
    check(set(results(fact(1, level=None))["lines"][0]["ratings"]) == {"not recorded"} and
          "Not rated" in model_results.describe(results(fact(1, level=None))), "a ticket without a level")
    check("No finished ticket" in model_results.describe(results()), "an empty board")


def the_transcripts(_cluster, root: Path) -> None:
    """Every model of a round, from what each CLI writes down."""
    say = lambda number, model, effort=None, at="10:00": json.dumps({  # noqa: E731
        "timestamp": f"2026-12-20T{at}:00Z", **({"effort": effort} if effort else {}),
        "message": {"id": f"m{number}", "model": model, "usage": {"input_tokens": 1, "output_tokens": 1}}})
    path = root / "talk.jsonl"

    def models(*lines: str, **window) -> list[tuple[str, str]]:
        path.write_text("\n".join(lines) + "\n")
        return [(m["model"], m["effort"]) for m in complexity_usage.parse_claude_usage(path, **window)["models"]]

    check(models(say(1, SONNET, "high"), say(2, SONNET, "high"), say(3, OPUS, "high")) == [(SONNET, "high"), (OPUS, "high")], "a switch")
    check(models(say(1, SONNET, "high"), say(2, SONNET, "low"), say(3, "<synthetic>")) == [(SONNET, "high"), (SONNET, "low")], "another effort")
    check(models(say(1, SONNET), say(2, SONNET, "high"), say(3, SONNET)) == [(SONNET, "high")], "a line that does not say its effort")
    late = complexity_usage._parse_iso_ts("2026-12-20T11:00:00Z")
    check(models(say(1, OPUS, "high"), say(2, SONNET, "high", "12:00"), since=late) == [(SONNET, "high")], "only this round's part of it")
    agents = root / "talk" / "subagents"
    agents.mkdir(parents=True)
    (agents / "a.jsonl").write_text(say(9, "claude-haiku-5-5", "low") + "\n")
    check(models(say(1, SONNET, "high")) == [(SONNET, "high")], "a subagent's model is not the role's")
    context = lambda model: json.dumps({"timestamp": "2026-12-20T10:00:00Z", "type": "turn_context", "payload": {"model": model, "effort": "high"}})  # noqa: E731
    count = lambda total: json.dumps({"timestamp": "2026-12-20T10:01:00Z", "type": "event_msg", "payload": {  # noqa: E731
        "type": "token_count", "info": {"total_token_usage": {"total_tokens": total}}}})
    path.write_text("\n".join([context("gpt-a"), count(5), count(5), context("gpt-b"), context("gpt-c"), count(9)]) + "\n")
    check(complexity_usage.parse_codex_usage(path)["models"] == [{"model": "gpt-a", "effort": "high"}, {"model": "gpt-c", "effort": "high"}],
          "Codex: a model that made no call did not work")


def the_listener(cluster, root: Path) -> None:
    """The listener names a round's models as it counts it, and goes back for a finished round counted before it did."""
    import ticket_size_measure_test as measure
    from datetime import datetime, timedelta, timezone

    desk = measure.Desk(cluster, "listens", root / "home")
    try:
        now = datetime.now(timezone.utc)
        old = now - timedelta(days=3)
        ticket, past = measure.new_ticket(desk.board, "now", assignee="app"), measure.new_ticket(desk.board, "past", assignee="app")
        desk.past(past, "app", "old-session", old)
        measure.finish(desk.board, past)
        desk.board.sql(f"SELECT ticket_board.record_ticket_token_usage('{past}', 'app', 1, '', 'claude', '{OPUS}', 'high', 2, 'old-session', "
                       "NULL, NULL, NULL, NULL, NULL, 1, '', 'claude_jsonl', 1);", desk.board.listener_url)
        desk.transcript("old-session", measure.said(old + timedelta(minutes=1), "o1", model=SONNET),
                        measure.said(old + timedelta(minutes=2), "o2", model=OPUS))
        desk.past(ticket, "app", "new-session", now - timedelta(minutes=5))
        desk.transcript("new-session", measure.said(now - timedelta(minutes=4), "n1", model=SONNET),
                        measure.said(now - timedelta(minutes=3), "n2", model=OPUS))
        desk.look()
        for which, what in ((ticket, "a round under way"), (past, "a finished one, counted before models were named")):
            found = json.loads(desk.board.sql(f"SELECT coalesce(models, 'null')::text FROM ticket_board.ticket_token_usage WHERE ticket_id = '{which}';"))
            check([m["model"] for m in found or []] == [SONNET, OPUS], (what, found))
        # On a board without the migration it counts as it did.
        desk.board.sql("DROP FUNCTION ticket_board.record_ticket_round_models(text, text, integer, jsonb);"
                       "UPDATE ticket_board.ticket_token_usage SET total_tokens = NULL, model_calls = NULL;")
        desk.listener._complexity_usage_state = {"last_run": None, "cache": {}}
        desk.look()
        check(desk.calls(ticket) == {("app", 1): 2} and desk.calls(past) == {("app", 1): 2}, (desk.calls(ticket), desk.calls(past)))
    finally:
        desk.board.close()


def copies(_cluster, _root: Path) -> None:
    import re

    text = MIGRATION.read_text()
    schema_function_drift.assert_no_drift(*re.findall(r"CREATE OR REPLACE FUNCTION ticket_board\.(\w+)\(", text))
    body = text.split("BEGIN;\n\n", 1)[1].rsplit("\nCOMMIT;", 1)[0]
    # A function a later migration replaced may stand elsewhere there; what is around it is as it was.
    schema = schema_function_drift.SCHEMA.read_text()
    replaced = [n for n in re.findall(r"CREATE OR REPLACE FUNCTION ticket_board\.(\w+)\(", text) if schema_function_drift.owning_migration(n).name != MIGRATION.name]
    parts = re.split("|".join(rf"CREATE OR REPLACE FUNCTION ticket_board\.{n}\([\s\S]*?\n\$\$;\n" for n in replaced), body) if replaced else [body]
    check(replaced == ["model_results_facts"] and len(parts) == 2, (replaced, len(parts)))
    for part in parts:
        check(part in schema, ("schema.sql carries the migration as it is", part[:300]))


if __name__ == "__main__":
    raise SystemExit(run("model_results_test", copies, who_built_it, what_happened, the_statistics, the_transcripts, the_listener, two_conversations, with_the_publisher, on_a_board))
