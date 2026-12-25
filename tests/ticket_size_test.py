#!/usr/bin/env python3
"""SYRD-1090: Router's size estimate, the size limits it is held to, and what a finished ticket teaches.

On a board built the way production builds one, over its HTTP service and the real command line:
* Router's one write with a size, without one, and as an older prompt makes it;
* a role with a `max_size` is not offered, given or left to claim a ticket above it or one with no size, and the refusal
  says why; the Director may assign it all the same and is warned;
* the Director's and the User's own size, which Router does not replace;
* a done ticket's measured size, judged against its first estimate and shown to Router with the similar cases;
* the workflow document, checked alike by Python and by the database;
* a board from the release before, upgraded.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import io
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from unittest import mock  # noqa: E402

import router_role_board_test as rrt  # noqa: E402  (isolates the tmux bus)
import psycopg  # noqa: E402
import schema_function_drift  # noqa: E402
from scripts.ticket_board import read_client, schema_compatibility, ticket_complexity, ticket_size, workflow_config, write_cli  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

fixture = rrt.fixture
MIGRATION = ROOT / "scripts/ticket_board/migrations/pgu1103_syrd1090_ticket_size.sql"
CHECKS = 0


def check(cond: object, detail: object) -> None:
    global CHECKS
    assert cond, detail
    CHECKS += 1


def limited(document: dict, **limits: str) -> dict:
    """The document with a `max_size` on each role named."""
    document = copy.deepcopy(document)
    for role in document["roles"]:
        if role["name"] in limits:
            role["max_size"] = limits[role["name"]]
    return document


def new_ticket(board, title: str, body: str = "Something to build.", state: str = "in_progress", assignee: str = "router") -> str:
    fixture.TEST_WRITE_TOKEN = board.server.write_token
    made = fixture.post_json(board.base, "/api/tickets/actions/create_ticket",
                             {"title": title, "body": body, "assignee": "director", "state": "analysis"}, caller="director", expect=201)
    ticket = (made.get("ticket") or made)["id"]
    if state != "analysis":
        answer = board.act(ticket, "route", "director", state=state, assignee=assignee)
        assert "ok" in answer, answer
    return ticket


def cli(board, role: str, *arguments: str) -> tuple[int, dict | None, str]:
    """The real command line, against this board: its exit status, the ticket it prints, and what it says on stderr."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = write_cli.main(["--board-url", board.base, "--socket", "", "--caller-role", role,
                                 f"--write-token={board.server.write_token}", *arguments])
        except SystemExit as refused:  # the parser's own refusal
            rc = int(refused.code or 0)
    return rc, json.loads(out.getvalue()) if rc == 0 else None, err.getvalue()


def used(board, ticket: str, role: str, round_no: int, calls: int | None, session: str = "s") -> None:
    """A round of `ticket` and the calls it took, as the listener records them."""
    board.sql(f"SELECT ticket_board.note_ticket_role_session('{ticket}', '{role}', 'claude', 'claude-opus-5-6', "
              f"'{session}{round_no}', NULL, NULL, '', NULL, true);", board.listener_url)
    board.sql("SELECT ticket_board.record_role_session_handed((SELECT max(id) FROM ticket_board.ticket_role_sessions "
              f"WHERE ticket_id = '{ticket}' AND role = '{role}'), clock_timestamp(), '');", board.listener_url)
    if calls is not None:
        board.sql(f"SELECT ticket_board.record_ticket_token_usage('{ticket}', '{role}', {round_no}, 'in_progress', 'claude', "
                  f"'claude-opus-5-6', 'high', NULL, '{session}{round_no}', 1, 1, 1, 1, 1, 4, '', 'claude_jsonl', {calls});",
                  board.listener_url)


def finish(board, ticket: str) -> None:
    answer = board.act(ticket, "force_move", "director", state="done", assignee="unassigned")
    assert "ok" in answer, answer


def router_writes(cluster) -> None:
    board = rrt.Board(cluster, "sizes", limited(rrt.example(True), main="small", app="medium"))
    try:
        # An older Router: no size in its command, its payload or the function it reaches.
        plain = new_ticket(board, "An older Router's ticket")
        answer = board.act(plain, "router_assign", "router", assignee="ops", revision=board.revision(plain))
        check("ok" in answer and board.where(plain) == ["in_progress", "ops"], answer)
        check(answer["ok"]["ticket"]["size"] is None, "no size was given, so the ticket has none")
        rated = new_ticket(board, "Rated by an older Router")
        answer = board.act(rated, "router_assign", "router", assignee="ops", revision=board.revision(rated), complexity=2,
                           complexity_reason="Two modules.")
        check("ok" in answer and answer["ok"]["ticket"]["complexity"]["level"] == 2 and answer["ok"]["ticket"]["size"] is None, answer)

        # What Router is shown: with no size yet, no limited role; each can still be had by a size that fits it.
        ticket = new_ticket(board, "Rename one label")
        routing = board.ticket(ticket)["routing"]
        check(routing["assignable"] == ["ops"], routing)
        check(routing["size_limits"] == {"main": {"max_size": "small", "eligible": False, "needs_size": True},
                                         "app": {"max_size": "medium", "eligible": False, "needs_size": True}}, routing)
        # Refused for the reason, and nothing about the ticket moves.
        before, revision = board.snapshot(ticket), board.revision(ticket)
        for wrong, words in (
            ({"assignee": "main"}, ["main takes tickets up to small, and", "has no size", "give its size in the same write"]),
            ({"assignee": "main", "size_reason": "It says nothing."}, ["has no size"]),
            ({"assignee": "main", "size": "medium", "size_reason": "Two pages."}, ["main takes tickets up to small, and", "is medium", "return it to the Director"]),
            ({"assignee": "app", "size": "large", "size_reason": "A migration."}, ["app takes tickets up to medium, and", "is large"]),
            ({"assignee": "ops", "size": "small"}, ["non-empty one-line reason"]),
            ({"assignee": "ops", "size": "tiny", "size_reason": "x"}, ["small, medium, or large"]),
            ({"assignee": "ops", "size": "small", "size_reason": "two\nlines"}, ["one line"]),
        ):
            answer = board.act(ticket, "router_assign", "router", revision=revision, **wrong)
            check(all(word in answer.get("refused", "") for word in words), (wrong, answer))
            check(board.snapshot(ticket) == before, f"a refused {wrong} changed the ticket")
        check(board.sql("SELECT count(*) FROM ticket_board.ticket_sizes;") == "0", "a refused size is not kept")
        # The database says the same with nothing in front of it.
        answer = board.as_router_sql(f"SELECT ticket_board.router_assign('{ticket}', 'main', '{revision}', NULL, '', 'medium', 'Two pages.')")
        check("main takes tickets up to small, and" in answer.get("refused", ""), answer)

        # Its one write, through the real command line, with both judgements.
        with tempfile.TemporaryDirectory() as folder:
            why, size_why = Path(folder, "why"), Path(folder, "size")
            why.write_text("A locking race.\n")
            size_why.write_text("One label in one file; `$HOME` stays as written.\n")
            rc, made, err = cli(board, "router", "router-assign", ticket, "--assignee", "main", "--revision", revision, "--complexity", "3",
                                "--complexity-reason-file", str(why), "--size", "small", "--size-reason-file", str(size_why))
        check(rc == 0 and not err, (rc, err))
        check(made["complexity"]["level"] == 3 and made["size"]["size"] == "small", "a hard ticket may be a small one")
        check(made["size"]["reason"] == "One label in one file; `$HOME` stays as written." and made["size"]["set_by"] == "router", made["size"])
        check(board.where(ticket) == ["in_progress", "main"] and "warning" not in made["size"], made["size"])
        check(board.sql(f"SELECT size || '|' || size_reason || '|' || complexity FROM ticket_board.router_decisions WHERE ticket_id = '{ticket}';")
              == "small|One label in one file; `$HOME` stays as written.|3", "Router's decision keeps what it said")
        check(made["routing"]["decisions"][-1]["size"] == "small" and "assignable" not in made["routing"], made["routing"])

        # A ticket that does not say enough: no size, and the note that says so.
        unclear = new_ticket(board, "Make it better")
        answer = board.act(unclear, "router_assign", "router", assignee="ops", revision=board.revision(unclear),
                           size_reason="It names no page.")
        size = answer["ok"]["ticket"]["size"]
        check("size" not in size and size["unsized_reason"] == "It names no page.", size)

        # Router's own earlier size counts when it leaves it out, and it may change that one.
        again = new_ticket(board, "Comes back")
        board.sql(f"SELECT ticket_board.store_ticket_size('{again}', 'medium', 'Two pages.', 'router', 'router_assign');")
        routing = board.ticket(again)["routing"]
        check(routing["size"] == "medium" and routing["assignable"] == ["app", "ops"] and "size_fixed" not in routing, routing)
        check(routing["size_limits"]["main"] == {"max_size": "small", "eligible": False, "needs_size": False}, routing)
        answer = board.act(again, "router_assign", "router", assignee="main", revision=board.revision(again))
        check("main takes tickets up to small, and" in answer.get("refused", "") and "is medium" in answer["refused"], answer)
        answer = board.act(again, "router_assign", "router", assignee="app", revision=board.revision(again), size="small", size_reason="Only one.")
        size = answer["ok"]["ticket"]["size"]
        check((size["size"], size["estimated_size"]) == ("small", "medium"), "the first size stays the estimate")
        check([(h.get("previous_size"), h["size"]) for h in size["history"]] == [(None, "medium"), ("medium", "small")], size)
        director(board)
    finally:
        board.close()


def director(board) -> None:
    ticket = new_ticket(board, "Move the store")
    for role in ("main", "router", "audit"):
        answer = board.act(ticket, "set_size", role, size="large", reason="A migration.")
        check("refused" in answer, (role, answer))
        answer = board.as_role_sql(role, f"SELECT ticket_board.set_ticket_size('{ticket}', 'large', 'A migration.')")
        check("only the Director or the User may set" in answer.get("refused", ""), (role, answer))
    for wrong in ({"size": "large"}, {"reason": "Why."}, {"size": "huge", "reason": "Why."}, {"size": "large", "clear": True, "reason": "Why."},
                  {"clear": True}, {"clear": "yes", "reason": "Why."}):
        check("refused" in board.act(ticket, "set_size", "director", **wrong), wrong)
    rc, _made, err = cli(board, "director", "set-size", ticket, "--size", "large")
    check(rc != 0, "a size needs a reason")
    rc, made, err = cli(board, "director", "set-size", ticket, "--size", "large", "--reason", "A migration of every table.")
    check(rc == 0 and made["size"]["size"] == "large" and made["size"]["set_by"] == "director", (rc, err))
    check(any(c["who"] == "director" and "Set size to large: A migration of every table." in c["text"] for c in made["comments"]), made["comments"])
    check(board.sql(f"SELECT new_value::text FROM ticket_board.ticket_field_audit WHERE ticket_id = '{ticket}' AND field = 'size';") == '"large"', "audited")

    # Router does not replace it, may repeat it, and is held to it.
    routing = board.ticket(ticket)["routing"]
    check(routing["size"] == "large" and routing["size_fixed"] is True and routing["assignable"] == ["ops"], routing)
    answer = board.act(ticket, "router_assign", "router", assignee="main", revision=board.revision(ticket), size="small", size_reason="Tiny.")
    check("was sized large by the Director; leave --size out" in answer.get("refused", ""), answer)
    answer = board.act(ticket, "router_assign", "router", assignee="ops", revision=board.revision(ticket), size="large", size_reason="Agreed.")
    size = answer["ok"]["ticket"]["size"]
    check((size["set_by"], size["reason"], len(size["history"])) == ("director", "A migration of every table.", 1), size)

    # The Director may still give it to a limited role, and is told.
    rc, made, err = cli(board, "director", "reassign", ticket, "--assignee", "main", "--reason", "Only main knows it.")
    check(rc == 0 and board.where(ticket) == ["in_progress", "main"], (rc, err))
    check(f"warning: main takes tickets up to small, and {ticket} is large" in err, err)
    shown = read_client.format_ticket(board.ticket(ticket))
    check(f"WARNING (size limit): main takes tickets up to small, and {ticket} is large" in shown and "Size: large (set by director)" in shown, shown)
    # Every command that gives a ticket to a limited role says so, and is quiet about one that has no limit. The two that
    # make a ticket place it themselves: neither names a state here, as neither usually does.
    makes = {
        "create-ticket": lambda role: ["--title", f"Made for {role}", "--body", "Something.", "--assignee", role],
        "file-bug": lambda role: ["--title", f"Broken for {role}", "--body", "It fails.", "--source-ticket-id", ticket, "--assignee", role],
    }
    places = {
        "route": lambda role: ["--state", "in_progress", "--assignee", role],
        "reassign": lambda role: ["--assignee", role, "--reason", "It fits."],
        "force-move": lambda role: ["--state", "in_progress", "--assignee", role],
        "override-move": lambda role: ["--state", "in_progress", "--assignee", role],
        "director-edit": lambda role: ["--set", f"assignee={role}", "--reason", "It fits."],
        "workflow-action": lambda role: ["route", "--payload-json", json.dumps({"state": "in_progress", "assignee": role})],
    }
    check({c.replace("-", "_") for c in (*makes, *places)} | {"set_size"} == ticket_size.ASSIGNING_COMMANDS, ticket_size.ASSIGNING_COMMANDS)
    commands = next(a for a in write_cli._build_parser()._actions if isinstance(a, argparse._SubParsersAction)).choices
    named = {name for name, parser in commands.items() if "--assignee" in parser._option_string_actions}
    # router-assign refuses instead, and set-audit-return only records where a kick-back would go.
    check(named - {"router-assign", "set-audit-return"} == {*makes, *places} - {"director-edit", "workflow-action"}, f"every command that names an assignee: {named}")
    for command, options in {**makes, **places}.items():
        for role in ("main", "ops"):
            sent = [] if command in makes else [
                new_ticket(board, f"{command} to {role}", assignee="app") if command in ("reassign", "director-edit") else new_ticket(board, f"{command} to {role}", state="analysis")]
            rc, made, err = cli(board, "director", command, *sent, *options(role))
            check(rc == 0 and board.where(made["id"]) == ["in_progress", role], (command, role, rc, err))
            check(err.strip() == (f"warning: main takes tickets up to small, and {made['id']} has no size" if role == "main" else ""), (command, role, err))
    rc, made, err = cli(board, "director", "set-size", ticket, "--clear", "--reason", "It was split.")
    check(rc == 0 and "size" not in made["size"] and f"{ticket} has no size" in err, (rc, err))
    # Work a limited role does take warns of nothing.
    rc, _made, err = cli(board, "director", "set-size", ticket, "--size", "small", "--reason", "What is left.")
    check(rc == 0 and not err, err)
    answer = board.act(ticket, "set_size", "user", size="medium", reason="I know this page.")
    check(answer["ok"]["ticket"]["size"]["set_by"] == "user", answer)
    check(board.sql(f"SELECT set_source FROM ticket_board.ticket_sizes WHERE ticket_id = '{ticket}';") == "user", "the User's own")


def learning(cluster) -> None:
    board = rrt.Board(cluster, "learned", rrt.example(True))
    try:
        body = "The sprocket cache returns stale gears after a restart and must be rebuilt."
        cases = {}
        for name, estimate, rounds, outcome in (
            ("too small", "small", [("ops", 45), ("ops", 39)], "too small"),  # its second round counts too
            ("right", "small", [("ops", 50)], "right"),
            ("too large", "large", [("main", 60), ("app", 60)], "too large"),
            ("no estimate", None, [("ops", 146)], None),
            ("unknown round", "small", [("ops", 20), ("ops", None)], None),
        ):
            ticket = new_ticket(board, f"Sprocket cache {name}", body, assignee="ops")
            if estimate:
                board.sql(f"SELECT ticket_board.store_ticket_size('{ticket}', '{estimate}', 'Guess.', 'router', 'router_assign');")
            counts: dict[str, int] = {}
            for role, calls in rounds:
                counts[role] = counts.get(role, 0) + 1
                used(board, ticket, role, counts[role], calls, session=f"{ticket}-{role}-")
            used(board, ticket, "audit", 1, 500, session=f"{ticket}-audit-")  # a reviewer's calls are not the ticket's size
            check("measured_size" not in (board.ticket(ticket)["size"] or {}), "nothing is judged before the ticket is done")
            finish(board, ticket)
            cases[name] = ticket
            check((board.ticket(ticket)["size"] or {}).get("outcome") == outcome, (name, board.ticket(ticket)["size"]))
        size = board.ticket(cases["too small"])["size"]
        check((size["measured_calls"], size["measured_size"], size["estimated_size"]) == (84, "medium", "small"), size)
        check(board.ticket(cases["right"])["size"]["measured_size"] == "small", "50 calls are still small")
        check(board.ticket(cases["too large"])["size"]["measured_size"] == "medium", "120 calls are still medium")
        check(board.ticket(cases["no estimate"])["size"]["measured_size"] == "large", "measured without an estimate")
        check("measured_size" not in board.ticket(cases["unknown round"])["size"], "a round nobody could count leaves the ticket unmeasured")
        shown = read_client.format_ticket(board.ticket(cases["too small"]))
        check("Measured size: medium (84 implementer calls; estimated small: too small)" in shown and "ops round 2: 39" in shown, shown)

        # A size given to a finished ticket is no estimate; its last calls, counted after it closed, still are its measure.
        board.act(cases["no estimate"], "set_size", "director", size="large", reason="Seen afterwards.")
        size = board.ticket(cases["no estimate"])["size"]
        check(size["size"] == "large" and "estimated_size" not in size and "outcome" not in size, size)
        used(board, cases["unknown round"], "ops", 3, 1, session="late")
        check("measured_size" not in board.ticket(cases["unknown round"])["size"], "round 2 is still unknown")
        board.sql(f"SELECT ticket_board.record_ticket_token_usage('{cases['unknown round']}', 'ops', 2, '', 'claude', '', '', NULL, '', "
                  "1, 1, 1, 1, 1, 4, '', 'claude_jsonl', 40);", board.listener_url)
        size = board.ticket(cases["unknown round"])["size"]
        check((size["measured_calls"], size["outcome"]) == (61, "too small"), size)
        # An older listener, which counts no calls, does not take them away.
        board.sql(f"SELECT ticket_board.record_ticket_token_usage('{cases['right']}', 'ops', 1, '', 'claude', '', '', NULL, '', "
                  "1, 1, 1, 1, 1, 9, '', 'claude_jsonl');", board.listener_url)
        check(board.ticket(cases["right"])["size"].get("measured_calls") == 50, "an older listener keeps the count")

        # Router sees it with the similar cases, in the hand-off's own words.
        for name in ("too small", "right"):
            board.sql(f"INSERT INTO ticket_board.ticket_complexity (ticket_id, complexity, reason, set_by) VALUES ('{cases[name]}', 1, 'x', 'router');"
                      f"INSERT INTO ticket_board.ticket_complexity_verdicts (ticket_id, needed_complexity, verdict, verdict_reason, actor, action) "
                      f"VALUES ('{cases[name]}', 2, 'too_low', 'More modules.', 'audit', 'audit_sign_off');")
        fresh = new_ticket(board, "Sprocket cache returns stale gears", body)
        similar = {c["ticket_id"]: c for c in board.ticket(fresh)["routing"]["similar_cases"]}
        case = similar[cases["too small"]]
        check((case["estimated_size"], case["measured_size"], case["measured_calls"], case["size_outcome"]) == ("small", "medium", 84, "too small"), case)
        check(case["line"].endswith(" -- size: estimated small, measured medium (84 calls): too small"), case)
        check(case["line"] in ticket_complexity.format_router_handoff_cases(list(similar.values())), "Router's hand-off says it")
        catalog = json.loads(board.sql("SELECT set_config('ticket_board.caller_role', 'director', false); "
                                       "SELECT ticket_board.complexity_catalog('sprocket', 'all', 20)::text;", board.service).splitlines()[-1])
        row = next(c for c in catalog["cases"] if c["ticket_id"] == cases["right"])
        check(row["size_outcome"] == "right" and row["line"].endswith("measured small (50 calls): right"), row)

        # Reopened work is not finished: judged again when it is.
        check("ok" in board.act(cases["right"], "force_move", "director", state="in_progress", assignee="ops"), "reopened")
        size = board.ticket(cases["right"])["size"]
        check("outcome" not in size and "measured_size" not in size and size["estimated_size"] == "small", size)
        used(board, cases["right"], "ops", 2, 1, session="reopened")
        finish(board, cases["right"])
        size = board.ticket(cases["right"])["size"]
        check((size["measured_calls"], size["outcome"]) == (51, "too small"), size)
        for calls in (0, 1, 50, 51, 120, 121, 301):
            check(board.sql(f"SELECT ticket_board.size_for_calls({calls});") == ticket_size.size_for_calls(calls), calls)
    finally:
        board.close()


def pulled(cluster) -> None:
    document = limited(rrt.pull_router(), main="medium")
    board = rrt.Board(cluster, "pulled", document)
    try:
        ready = {}
        for size in (None, "small", "medium", "large"):
            ticket = new_ticket(board, f"Ready {size}", state="analysis")
            answer = board.act(ticket, "admit", "director")
            check("ok" in answer and board.where(ticket)[0] == "ready", answer)
            if size:
                board.sql(f"SELECT ticket_board.store_ticket_size('{ticket}', '{size}', 'Guess.', 'router', 'router_assign');")
            ready[size] = ticket
        may = lambda role, ticket: board.sql(f"SELECT ticket_board.ticket_ready_for_pull('{ticket}', '{role}');") == "t"  # noqa: E731
        check([may("main", ready[s]) for s in (None, "small", "medium", "large")] == [False, True, True, False], "main claims what it takes")
        check(all(may("app", t) for t in ready.values()), "a role with no limit claims any")
        check("ok" in board.act(ready["medium"], "force_move", "director", state="analysis", assignee="director"), "out of the way")
        check("ok" in board.as_role_sql("main", "SELECT ticket_board.claim_ready_ticket('main')"), "main asks for work")
        check(board.where(ready["small"]) == ["in_progress", "main"] and board.where(ready[None]) == ["ready", "unassigned"],
              "main's claim passes over the older ticket that has no size")
        board.sql(f"SET session_replication_role = replica; UPDATE ticket_board.tickets SET queued_for_assignee = 'main' WHERE id = '{ready['large']}';")
        check(may("main", ready["large"]) and not may("app", ready["large"]), "pinned by the Director, it is main's all the same")
        check("main takes tickets up to medium" in board.ticket(ready["large"])["size"]["warning"], "and the ticket says so")
    finally:
        board.close()


def documents(cluster) -> None:
    """Python and the database refuse and accept the same documents, for the same reason."""
    admin = rrt.build_board(cluster, "documents")
    base = rrt.example(False)
    for role in base["roles"]:
        if role["name"] in ("main", "audit"):
            role.update(runtime="claude", ephemeral=True)

    def says(document: dict) -> tuple[str, str]:
        try:
            workflow_config.validate(copy.deepcopy(document))
            python = ""
        except Exception as exc:
            python = str(exc)
        with psycopg.connect(admin) as conn:
            try:
                conn.execute("SELECT ticket_board.validate_declared_workflow(%s::jsonb)", (json.dumps(document),))
                database = ""
            except Exception as exc:
                database = str(exc).splitlines()[0]
        return python, database

    def with_role(name: str, **fields) -> dict:
        document = copy.deepcopy(base)
        next(r for r in document["roles"] if r["name"] == name).update(fields)
        return document

    entry = {"runtime": "agy", "model": "gemini-4-neon-medium"}
    for fields in ({"max_size": "small"}, {"max_size": "large"}, {"fallbacks": [{**entry, "max_size": "medium"}]},
                   {"fallbacks": {"mode": "ranked", "max_size": {"agy-gemini": "small", "codex": "medium"}}},
                   {"fallbacks": {"mode": "ranked", "max_size": {}, "entries": [{**entry, "max_size": "small"}]}}):
        check(says(with_role("main", **fields)) == ("", ""), (fields, says(with_role("main", **fields))))
    role_words, map_words = "must be small, medium, or large", "must map known providers to small, medium, or large"
    for name, fields, words in (
        ("main", {"max_size": "tiny"}, role_words), ("main", {"max_size": 1}, role_words), ("main", {"max_size": None}, role_words),
        ("main", {"max_size": ["small"]}, role_words),
        ("main", {"fallbacks": [{**entry, "max_size": "tiny"}]}, role_words), ("main", {"fallbacks": [{**entry, "max_size": None}]}, role_words),
        ("main", {"fallbacks": {"mode": "ranked", "max_size": "small"}}, map_words),
        ("main", {"fallbacks": {"mode": "ranked", "max_size": {"openrouter": "small"}}}, map_words),
        ("main", {"fallbacks": {"mode": "ranked", "max_size": {"codex": "tiny"}}}, map_words),
        ("main", {"fallbacks": {"mode": "ranked", "max_size": {"codex": None}}}, map_words),
        ("audit", {"max_size": "small"}, "only a role that implements may set it"),
        ("audit", {"fallbacks": [{**entry, "max_size": "small"}]}, "only a role that implements may set it"),
        ("audit", {"fallbacks": {"mode": "ranked", "max_size": {"codex": "small"}}, "fallback_level": 3}, "only a role that implements may set it"),
    ):
        python, database = says(with_role(name, **fields))
        check(words in python and python == database, (fields, python, database))


def rollback_documents() -> dict[str, dict]:
    """What `main` may declare about sizes, by name: each place a limit can stand, alone and beside an entry without one."""
    plain = {"runtime": "agy", "model": "gemini-4-neon-medium"}
    other = {"runtime": "codex", "model": "gpt-6.1-terra"}
    small = {**other, "max_size": "small"}
    ranked = lambda **more: {"fallbacks": {"mode": "ranked", **more}}  # noqa: E731
    return {
        "nothing": {}, "the role": {"max_size": "small"},
        "a list without": {"fallbacks": [plain, other]}, "a list of one": {"fallbacks": [small]},
        "the second of a list": {"fallbacks": [plain, small]}, "the first of a list": {"fallbacks": [small, plain]},
        "ranked without": ranked(), "ranked providers": ranked(max_size={"codex": "small"}), "an empty map": ranked(max_size={}),
        "ranked entries without": ranked(entries=[plain, other]),
        "the second ranked entry": ranked(entries=[plain, small]), "the first ranked entry": ranked(entries=[small, plain]),
    }


def upgraded(cluster, root: Path) -> None:
    """The board of the release before, with a finished ticket and one Router holds."""
    with mock.patch.object(rrt, "MIGRATION", MIGRATION):
        before = rrt.before_tree(root / "before")
    old = rrt.build_board(cluster, "upgraded", before=before)
    psql = lambda text: fixture.psql(old, text).strip()  # noqa: E731
    fixture.seed_postgres_ticket(old, "PGU-1", title="done before", state="done", assignee="director")
    fixture.seed_postgres_ticket(old, "PGU-2", title="with router", state="in_progress", assignee="main")
    psql("INSERT INTO ticket_board.ticket_role_sessions (ticket_id, role, runtime, model, session_id) VALUES ('PGU-1', 'main', 'claude', 'm', 'past');"
         "INSERT INTO ticket_board.ticket_token_usage (ticket_id, role, round, runtime, session_id, total_tokens) VALUES ('PGU-1', 'main', 1, 'claude', 'past', 77);")
    check(psql("SELECT to_regclass('ticket_board.ticket_sizes') IS NULL;") == "t", "the board before has no sizes")
    # What the release before makes of each document as it reads it: a rollback is safe for those it accepts.
    documents_by_name = {}
    for name, fields in rollback_documents().items():
        documents_by_name[name] = rrt.example(False)
        next(r for r in documents_by_name[name]["roles"] if r["name"] == "main").update(runtime="claude", ephemeral=True, **fields)
    asked = subprocess.run([sys.executable, "-B", "-c", """
import json, sys
from scripts.ticket_board import workflow_config
said = {}
for name, document in json.load(sys.stdin).items():
    try:
        workflow_config.validate(document); said[name] = ""
    except ValueError as exc:
        said[name] = str(exc)
print(json.dumps(said))"""], cwd=before, input=json.dumps(documents_by_name), capture_output=True, text=True, timeout=120)
    check(asked.returncode == 0, asked.stderr[-800:])
    refusals = json.loads(asked.stdout)
    for name, fields in rollback_documents().items():
        check(bool(refusals[name]) == ("max_size" in json.dumps(fields)), f"the release before, on {name}: {refusals[name]!r}")
    documents_of = "SELECT json_agg(t ORDER BY t.id)::text FROM ticket_board.tickets t;"
    was = psql(documents_of)
    rrt.migrate(old)
    check(psql(documents_of) == was, "the upgrade leaves every ticket as it was")
    check(psql("SELECT total_tokens || '|' || coalesce(model_calls::text, 'not counted') FROM ticket_board.ticket_token_usage;") == "77|not counted", "past usage")
    listener = lambda text: fixture.psql(old, f"SET ROLE ticket_board_listener; {text}").strip().splitlines()[-1]  # noqa: E731
    listener("SELECT ticket_board.record_ticket_token_usage('PGU-1', 'main', 1, '', 'claude', '', '', NULL, 'past', 1, 1, 1, 1, 1, 77, '', 'claude_jsonl', 63);")
    size = json.loads(psql("SELECT ticket_board.ticket_size_status('PGU-1')::text;"))
    check((size["measured_calls"], size["measured_size"], size.get("outcome")) == (63, "medium", None), size)
    for again in schema_function_drift.migrations_from(MIGRATION):  # by hand, with what replaced its functions since
        psql(again.read_text())
    check(json.loads(psql("SELECT ticket_board.ticket_size_status('PGU-1')::text;")) == size, "a second run changes nothing")

    # The rollback check says of each document what the release before says of it.
    condition = schema_compatibility.DECLARED[MIGRATION.name].holds_while
    for name, document in documents_by_name.items():
        with psycopg.connect(old) as conn:
            conn.execute("DELETE FROM ticket_board.workflow_roles")
            for role in document["roles"]:
                conn.execute("INSERT INTO ticket_board.workflow_roles (name, definition) VALUES (%s, %s::jsonb)", (role["name"], json.dumps(role)))
            check(conn.execute(f"SELECT {condition}").fetchone()[0] is (not refusals[name]), f"rollback with a limit on {name}: the older release says {refusals[name]!r}")
            conn.rollback()

    # A fresh board and an upgraded one end up the same: functions, grants, columns, constraints and triggers.
    fresh = rrt.build_board(cluster, "fresh")
    for what, query in {
        "functions": "SELECT p.oid::regprocedure::text || ' ' || md5(pg_get_functiondef(p.oid)) || ' ' || coalesce(array_to_string(ARRAY("
                     "SELECT a::text FROM unnest(proacl) a ORDER BY 1), ','), '') FROM pg_proc p WHERE pronamespace = 'ticket_board'::regnamespace AND prokind = 'f' ORDER BY 1;",
        "columns": "SELECT table_name || '.' || column_name || ' ' || data_type || coalesce(column_default, '') || is_nullable "
                   "FROM information_schema.columns WHERE table_schema = 'ticket_board' ORDER BY 1;",
        "constraints": "SELECT conrelid::regclass || ' ' || pg_get_constraintdef(oid) FROM pg_constraint WHERE connamespace = 'ticket_board'::regnamespace ORDER BY 1;",
        "triggers": "SELECT pg_get_triggerdef(oid) FROM pg_trigger WHERE NOT tgisinternal ORDER BY 1;",
        "table grants": "SELECT relname || ' ' || coalesce(array_to_string(ARRAY(SELECT a::text FROM unnest(relacl) a ORDER BY 1), ','), '') "
                        "FROM pg_class WHERE relnamespace = 'ticket_board'::regnamespace AND relkind IN ('r', 'S') ORDER BY 1;",
    }.items():
        one, other = set(fixture.psql(fresh, query).splitlines()), set(fixture.psql(old, query).splitlines())
        check(one and one == other, (what, sorted(one ^ other)[:6]))
    # schema.sql alone, as a board has it before rbac.sql, carries the migration's own grants.
    fixture.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), "-U", "postgres", "schema_only"])
    alone = fixture.conninfo(cluster.socket_dir, cluster.port, "schema_only")
    fixture.psql(alone, fixture.SCHEMA_PATH.read_text())
    granted = re.findall(r"\n        GRANT (SELECT|EXECUTE) ON (?:FUNCTION)?\s*(.*?) TO (\w+);", MIGRATION.read_text(), re.S)
    check(len(granted) == 4, granted)
    for right, things, role in granted:
        for thing in re.findall(r"ticket_board\.\w+(?:\([^)]*\))?", things):
            kind = "function" if "(" in thing else "table"
            check(fixture.psql(alone, f"SELECT has_{kind}_privilege('{role}', '{thing}', '{right}');").strip() == "t", (role, right, thing))
    names = set(re.findall(r"CREATE OR REPLACE FUNCTION ticket_board\.(\w+)\(", MIGRATION.read_text()))
    # These three have older copies further up schema.sql, which the comparison above covers.
    schema_function_drift.assert_no_drift(*sorted(names - {"router_assign", "ticket_routing", "validate_role_fallbacks"}))


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd1090-") as folder, temporary_cluster(prefix="syrd1090-", shutdown="immediate") as cluster:
        for part in (documents, router_writes, learning, pulled):
            part(cluster)
        upgraded(cluster, Path(folder))
    print(f"ticket_size_test: ok ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
