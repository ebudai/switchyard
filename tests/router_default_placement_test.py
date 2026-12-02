#!/usr/bin/env python3
"""SYRD-941: in a project that runs a Router, a new ticket goes to the Router by default; nothing else changes.

Production-built boards (router_role_board_test's rig: schema.sql, roles, rbac.sql, every migration, the real HTTP
server and listener, every active role's pane registered as a running process):

- **a Router board:** `create-ticket` naming no state (as the Director, and as an implementer), the board page's create
  (no initial_state), `file_bug` and a tenant's report each land in Implementation assigned to the Router, which is
  told once, and the Director is not; `--draft`, `--state backlog`, `--state analysis`, `--assignee main` (a direct
  route) and `--assignee director` each keep their meaning; the Director overrides the Router's hold, and its pick;
  with the Router not running, a new ticket stays in triage and the board says why;
- **a plan-gated Router board:** a new ticket stays in triage, with the gate's own words;
- **a board with no Router:** creation is as it was.
"""

from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import router_role_board_test as rig  # noqa: E402
from router_role_board_test import Board, example, fixture, to  # noqa: E402
from scripts.ticket_board import plan_gate  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def create(board: Board, caller: str, **payload) -> dict:
    fixture.TEST_WRITE_TOKEN = board.server.write_token
    try:
        return fixture.post_json(board.base, "/api/tickets/actions/create_ticket",
                                 {"title": payload.pop("title", "a new ticket"), "body": "b", **payload},
                                 caller=caller, expect=201)["ticket"]
    except AssertionError as exc:
        return {"refused": str(exc)}


def cli(board: Board, caller: str, *argv: str) -> tuple:
    """`ticket-board-write` itself, as a role runs it -- its parser, its client -- against the board; (state, assignee)
    of the ticket it made, or its refusal."""
    import contextlib
    import io

    from scripts.ticket_board import write_cli

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = write_cli.main(["--board-url", board.base, "--caller-role", caller,
                                   f"--write-token={board.server.write_token}", *argv])
        except SystemExit as exc:
            code = int(exc.code or 0)
    if code != 0:
        return ("refused", (out.getvalue() + err.getvalue())[-300:])
    ticket = json.loads(out.getvalue().strip().splitlines()[-1])
    ticket = ticket.get("ticket", ticket)
    return (ticket.get("state"), ticket.get("assignee"))


def directorctl(board: Board, *argv: str) -> tuple:
    """`directorctl ticket-create` itself, run as the Director runs it, against the board (SYRD-954); (state,
    assignee) of the ticket it made, or its refusal."""
    import subprocess

    env = {k: v for k, v in os.environ.items() if not k.startswith(rig.PANE_ENV_PREFIXES)}
    env["TICKET_BOARD_WRITE_TOKEN"] = board.server.write_token
    done = subprocess.run(["bash", str(ROOT / "scripts" / "directorctl"), "ticket-create", "--board-url", board.base,
                           "--title", "from directorctl", "--body", "b", *argv],
                          capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=120)
    if done.returncode != 0:
        return ("refused", (done.stdout + done.stderr)[-300:])
    ticket = json.loads(done.stdout.strip().splitlines()[-1])
    return (ticket.get("state"), ticket.get("assignee"))


def intake(board: Board, decision: str) -> dict:
    fixture.TEST_WRITE_TOKEN = board.server.write_token
    return fixture.post_json(board.base, "/api/tickets/actions/set_report_intake",
                             {"backlog_requests": decision, "reason": "the Director decides reports"},
                             caller="director", expect=200)


def queued(board: Board, ticket: str) -> list:
    return json.loads(board.sql("SELECT coalesce(json_agg(json_build_array(target_role, kind) ORDER BY id), '[]')::text "
                                f"FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{ticket}';"))


def comments(board: Board, ticket: str) -> list:
    return json.loads(board.sql("SELECT coalesce(json_agg(json_build_array(who, text) ORDER BY id), '[]')::text "
                                f"FROM ticket_board.ticket_comments WHERE ticket_id = '{ticket}';"))


def scenario() -> dict:
    seen: dict = {}
    with temporary_cluster(prefix="s941", shutdown="immediate") as cluster:
        board = Board(cluster, "routed", example(router=True))
        try:
            board.one_pass()
            board.sent.clear()
            # The default, from every way a ticket is made.
            made = {"director": create(board, "director"), "main": create(board, "main"),
                    "page": create(board, "user", title="from the board page")}
            seen["created"] = {k: (v.get("state"), v.get("assignee")) if "id" in v else v for k, v in made.items()}
            seen["queued"] = {k: queued(board, v["id"]) for k, v in made.items() if "id" in v}
            fixture.TEST_WRITE_TOKEN = board.server.write_token
            parent = made["director"]["id"]
            bug = fixture.post_json(board.base, "/api/tickets/actions/file_bug",
                                    {"title": "a bug", "body": "b", "source_ticket_id": parent}, caller="main",
                                    expect=201)["ticket"]
            seen["bug"] = (bug["state"], bug["assignee"], bug.get("parent_id"))
            report = board.app.file_report(title="a report from otto", body="b", origin_project="otto")
            seen["report"] = (report["state"], report["assignee"], report.get("origin_project"))
            batch = []
            for _ in range(10):  # the rig's pane is busy once handed a notice: one delivery a pass, until none is left
                board.busy.clear()
                got = board.one_pass()
                if not got:
                    break
                batch += got
            seen["router told"] = sorted(m.split(" ")[0] for m in to(batch, "router"))
            seen["director told"] = [m for m in to(batch, "director")
                                     if any(t["id"] in m for t in (*made.values(), bug, report) if "id" in t)]
            seen["ids"] = sorted([*(t["id"] for t in made.values() if "id" in t), bug["id"], report["id"]])
            # Audit's kick-back: the command roles actually run names no state unless asked.
            seen["cli"] = {"plain, director": cli(board, "director", "create-ticket", "--title", "t", "--body", "b"),
                           "plain, main": cli(board, "main", "create-ticket", "--title", "t", "--body", "b"),
                           "--state analysis": cli(board, "director", "create-ticket", "--title", "t", "--body", "b",
                                                   "--state", "analysis"),
                           "--assignee main": cli(board, "director", "create-ticket", "--title", "t", "--body", "b",
                                                  "--assignee", "main"),
                           "--draft": cli(board, "director", "create-ticket", "--title", "t", "--body", "b", "--draft")}
            # Each explicit deviation keeps its meaning.
            seen["deviations"] = {
                "draft": create(board, "director", initial_state="draft"),
                "backlog": create(board, "director", state="backlog"),
                "analysis": create(board, "director", state="analysis"),
                "assignee main": create(board, "director", assignee="main"),
                "assignee director": create(board, "director", assignee="director"),
            }
            seen["deviations"] = {k: (v.get("state"), v.get("assignee")) if "id" in v else v
                                  for k, v in seen["deviations"].items()}
            # The Director overrides: while the Router holds it, and after the Router's pick.
            held = create(board, "main", title="the Router holds this one")["id"]
            seen["override while held"] = board.act(held, "reassign", "director", assignee="app",
                                                    reason="the Director's choice")
            seen["after override"] = board.where(held)
            picked = create(board, "main", title="the Router picks this one")["id"]
            seen["router pick"] = board.act(picked, "router_assign", "router", assignee="main",
                                            revision=board.revision(picked))
            seen["override after pick"] = board.act(picked, "reassign", "director", assignee="ops",
                                                    reason="a correction")
            seen["after correction"] = board.where(picked)
            # The Router not running: a new ticket stays in triage, and the board says why.
            board.sql("DELETE FROM ticket_board.role_runtime_assignments WHERE role = 'router';")
            stopped = create(board, "main", title="made while the Router is stopped")
            seen["router stopped"] = (stopped.get("state"), stopped.get("assignee"))
            seen["router stopped said"] = comments(board, stopped["id"])
            seen["router stopped queued"] = queued(board, stopped["id"])
        finally:
            board.close()

        # SYRD-954: a report's Backlog request, on a Router board, under each intake policy; and directorctl.
        reports = Board(cluster, "reports", example(router=True))
        try:
            reports.one_pass()
            asked = {}
            for decision in ("backlog", "triage"):
                intake(reports, decision)
                filed = reports.app.file_report(title=f"deferred, {decision}", body="b", origin_project="otto",
                                                requested_stage="backlog")
                plain_report = reports.app.file_report(title=f"no request, {decision}", body="b",
                                                       origin_project="otto")
                asked[decision] = {"requested": (filed["state"], filed["assignee"]),
                                   "said": [text for who, text in comments(reports, filed["id"])
                                            if who == "ticket_board_service"],
                                   "not requested": (plain_report["state"], plain_report["assignee"])}
            seen["report requests"] = asked
            seen["directorctl"] = {"plain": directorctl(reports),
                                   "--state analysis": directorctl(reports, "--state", "analysis"),
                                   "--assignee main": directorctl(reports, "--assignee", "main"),
                                   "--state backlog": directorctl(reports, "--state", "backlog")}
        finally:
            reports.close()

        gated = Board(cluster, "gated", plan_gate.with_plan_gate(example(router=True), owner="main"))
        try:
            ticket = create(gated, "director", title="no deliverable yet")
            seen["gated"] = (ticket.get("state"), ticket.get("assignee"))
            seen["gated said"] = comments(gated, ticket["id"]) if "id" in ticket else ticket
        finally:
            gated.close()

        plain = Board(cluster, "plain", example(router=False))
        try:
            seen["directorctl, no router"] = directorctl(plain)
            made = {"default": create(plain, "director"), "main": create(plain, "main"),
                    "report": plain.app.file_report(title="r", body="b", origin_project="otto")}
            seen["no router"] = {k: (v.get("state"), v.get("assignee")) if "id" in v else v for k, v in made.items()}
            seen["no router said"] = {k: comments(plain, v["id"]) for k, v in made.items() if "id" in v}
        finally:
            plain.close()
    return seen


def main() -> int:
    for key in [k for k in os.environ if k.startswith(rig.PANE_ENV_PREFIXES)]:
        os.environ.pop(key)
    got = scenario()
    impl = "in_progress"
    check(got["created"] == {"director": (impl, "router"), "main": (impl, "router"), "page": (impl, "router")},
          f"create-ticket naming no state, from the Director, an implementer and the board page: with the Router: "
          f"{got['created']}")
    check(got["cli"] == {"plain, director": (impl, "router"), "plain, main": (impl, "router"),
                         "--state analysis": ("analysis", "unassigned"), "--assignee main": (impl, "main"),
                         "--draft": ("draft", "director")},
          f"ticket-board-write create-ticket itself: with no --state the Router's; --state analysis triage; --assignee "
          f"main a direct route; --draft a draft: {got['cli']}")
    check(got["bug"][:2] == (impl, "router") and got["report"][:2] == (impl, "router") and got["report"][2] == "otto",
          f"file_bug and a tenant's report too: {got['bug']} {got['report']}")
    check(all(q == [["router", "transition"]] for q in got["queued"].values()),
          f"one notice each, the Router's, and none for the Director: {got['queued']}")
    check(len(got["router told"]) >= 1 and set(got["router told"]) <= set(got["ids"])
          and len(set(got["router told"])) == len(got["router told"]) and got["director told"] == [],
          f"the Router is told (one ticket at a time, as it reads them), never twice, and the Director of none: "
          f"{got['router told']} {got['director told']}")
    check(got["deviations"] == {"draft": ("draft", "director"), "backlog": ("backlog", "unassigned"),
                                "analysis": ("analysis", "unassigned"), "assignee main": (impl, "main"),
                                "assignee director": ("analysis", "director")},
          f"--draft (the draft stage's owner, as before), --state backlog, --state analysis, --assignee main (a direct route), --assignee director: "
          f"{got['deviations']}")
    honoured, kept = got["report requests"]["backlog"], got["report requests"]["triage"]
    check(honoured["requested"] == ("backlog", "unassigned") and honoured["not requested"] == (impl, "router")
          and len(honoured["said"]) == 1 and "honours that request" in honoured["said"][0],
          f"a report asking for Backlog, where the intake policy honours it: in backlog, unassigned, never the "
          f"Router's (a report asking nothing still is): {honoured}")
    check(kept["requested"] == (impl, "router") and kept["not requested"] == (impl, "router")
          and len(kept["said"]) == 1 and "requested Backlog" in kept["said"][0]
          and "keeps reports in Triage" in kept["said"][0],
          f"where the policy keeps reports in triage: a Backlog request gets the default like any report, and the "
          f"request is still written on it: {kept}")
    check(got["directorctl"] == {"plain": (impl, "router"), "--state analysis": ("analysis", "unassigned"),
                                 "--assignee main": (impl, "main"), "--state backlog": ("backlog", "unassigned")}
          and got["directorctl, no router"] == ("analysis", "unassigned"),
          f"directorctl ticket-create places as create-ticket does: naming no state, the Router's; --state analysis "
          f"triage; --assignee main a direct route; --state backlog backlog; with no Router, triage: "
          f"{got['directorctl']} {got['directorctl, no router']}")
    check("ok" in got["override while held"] and got["after override"] == [impl, "app"],
          f"the Director reassigns a ticket the Router holds: {got['override while held']} {got['after override']}")
    check("ok" in got["router pick"] and "ok" in got["override after pick"] and got["after correction"] == [impl, "ops"],
          f"and corrects the Router's pick: {got['router pick']} {got['override after pick']} {got['after correction']}")
    check(got["router stopped"] == ("analysis", "unassigned")
          and any(who == "ticket_board_service" and "Not routed to the Router: Router is not running" in text
                  and "route it to an Implementation owner directly" in text for who, text in got["router stopped said"])
          and got["router stopped queued"] == [["director", "triage"]],
          f"the Router not running: in triage, the board says why, and the Director is told as for any new ticket: "
          f"{got['router stopped']} {got['router stopped said']} {got['router stopped queued']}")
    check(got["gated"] == ("analysis", "unassigned")
          and any("Not routed to the Router" in text and "names no deliverable" in text and "plan-gated board" in text
                  for _who, text in got["gated said"]),
          f"the plan gate: in triage, with the gate's own words: {got['gated']} {got['gated said']}")
    check(got["no router"] == {"default": ("analysis", "unassigned"), "main": ("analysis", "unassigned"),
                               "report": ("analysis", "unassigned")},
          f"a board with no Router: as it was: {got['no router']}")
    check(all(said == [] for said in got["no router said"].values()),
          f"and the board says nothing about a Router it does not run: {got['no router said']}")
    print(f"router_default_placement_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
