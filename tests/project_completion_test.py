#!/usr/bin/env python3
"""SYRD-924: a project's `completed` flag, and the Director then the User told when a project not marked complete has no
work set up.

Against a production-built board (schema.sql, roles, rbac.sql, every migration) whose declared workflow names its
stages its own way -- "icebox" is Backlog's shape, "shipped" and "dropped" are terminal, and "triage", "build",
"owner_review" and the rest are work -- with the real HTTP server and the listener's own pass:

- **The flag:** false by default; the User marks it complete, through the board page as the User; every role -- the
  Director included -- is refused, at the database too, with a refusal naming the User; the Director (and the User) may
  reopen it, a role without the control capability may not; each change is recorded, with how much was in work.
- **What counts:** no ticket in a parking or terminal stage counts; one in any other stage does, held or blocked too.
- **The notice:** an empty board gets exactly one Director notice, after the grace; a successor filed within the grace
  means none; it re-arms when work comes and goes, and when the flag is cleared; marking the project complete withdraws
  a notice still queued and suppresses new ones.
- **The escalation:** with nothing set up for the escalation's time after the Director's notice, one board-wide
  user_events row (project_incomplete) for the phone bridge, standing while the spell is on; never a second in that
  spell, never again to the Director; work or the flag within the time means none. A board with no ticket at all is
  recorded, not told, and still escalates.
- **The migration** on an existing board (main's tree, with tickets) and on a fresh one; `board_diagnostics()`'s
  `project`, and `GET /api/project-completion`.
- **The phone bridge:** the kind is accepted board-wide, its message names the time and counts and links the board, and
  `--event project_incomplete=off` turns it off.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
#: Main's commit this ticket is cut from: the existing board's tree.
BEFORE = "e7ea0fca308e15c9d45fe87807d7c214e9ffdd6a"
CHECKS = 0
RENAMES = {"backlog": "icebox", "done": "shipped", "cancelled": "dropped", "analysis": "triage",
           "in_progress": "build", "user_review": "owner_review"}


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def renamed(value, names: dict):
    if isinstance(value, str):
        return names.get(value, value)
    if isinstance(value, list):
        return [renamed(v, names) for v in value]
    if isinstance(value, dict):
        return {k: renamed(v, names) for k, v in value.items()}
    return value


def tree_at(commit: str, into: Path) -> Path:
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", commit, "scripts", "examples", "tests"],
                             check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(into, filter="data")
    return into


def another_board(fixture, cluster, root: Path, dbname: str, migrate) -> str:
    """A second board in the same cluster, as build_board makes one, without making the cluster's roles again."""
    admin = fixture.conninfo(cluster.socket_dir, cluster.port, dbname)
    fixture.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), "-U", "postgres", dbname])
    fixture.psql(admin, (root / "scripts/ticket_board/schema.sql").read_text())
    fixture.psql(admin, (root / "scripts/ticket_board/rbac.sql").read_text())
    migrate(fixture, admin, root)
    return admin


def scenario() -> dict:
    for extra in (str(ROOT), str(ROOT / "tests")):
        if extra not in sys.path:
            sys.path.insert(0, extra)
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    import psycopg
    import ticket_board_write_api_test as fixture
    from assigned_implementation_queue_test import build_board, migrate, workflow
    from scripts.ticket_board import project_completion
    from scripts.ticket_board.notify_listener import TicketBoardNotifyListener
    from temporary_cluster import temporary_cluster

    seen: dict = {}
    cfg = renamed(workflow(ROOT), RENAMES)
    cfg["remove_stages"] = sorted(RENAMES)  # the board's legacy stages, under their old names, go
    with temporary_cluster(prefix="s924", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd924.") as tmp:
        admin = build_board(fixture, cluster, ROOT, "board")
        app = fixture.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
                                     database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board",
                                                                   fixture.SERVICE_ROLE))
        server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
        fixture.TEST_WRITE_TOKEN = server.write_token
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        service_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
        listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        app.apply_workflow(cfg, expected_revision=0, dry_run=False, caller_role="director")

        def sql(statement: str, url: str = admin) -> str:
            return fixture.psql(url, statement).strip()

        def as_db(caller: str, statement: str) -> str:
            """A statement as the board service, with the caller the server would set: the database's own answer."""
            try:
                return "ok: " + sql(f"BEGIN; SELECT set_config('ticket_board.caller_role', '{caller}', true); "
                                    f"{statement}; COMMIT;", service_url)
            except AssertionError as exc:
                return f"refused: {exc}"

        def write(caller: str, payload: dict) -> dict:
            try:
                return {"ok": fixture.post_json(base, "/api/tickets/actions/set_project_completed", payload, caller=caller)}
            except Exception as exc:  # a refusal is an answer
                return {"refused": str(exc)}

        def status() -> dict:
            with urllib.request.urlopen(base + project_completion.PATH, timeout=5) as answer:
                return json.loads(answer.read())

        owners = {st["name"]: (st.get("owners") or ["unassigned"])[0] for st in cfg["stages"]}

        def ticket(tid: str, state: str, assignee: str | None = None) -> None:
            fixture.seed_postgres_ticket(admin, tid, title=tid, state=state, assignee=assignee or owners[state],
                                         commit_exempt=True)

        def move(tid: str, state: str) -> None:
            fixture.post_json(base, f"/api/tickets/{tid}/actions/force_move",
                              {"state": state, "assignee": owners[state], "reason": "the test moves it"},
                              caller="director")

        def settle(minutes: float = 5) -> None:
            """Every ticket's last stage change, and the empty spell, that long ago."""
            sql(f"UPDATE ticket_board.ticket_notification_state SET entered_current_state_at = "
                f"entered_current_state_at - interval '{minutes} minutes';"
                f"UPDATE ticket_board.project_idle_state SET empty_since = empty_since - interval '{minutes} minutes';")

        def due_escalation() -> None:
            sql("UPDATE ticket_board.project_idle_episodes SET escalate_at = clock_timestamp() - interval '1 second' "
                "WHERE closed_at IS NULL;")

        sent: list[tuple[str, str]] = []
        busy: set[str] = set()

        def one_pass() -> list[str]:
            """The listener's pass: its evaluation (as listen_once runs it), then its deliveries."""
            listener = TicketBoardNotifyListener(
                conninfo=listener_url, sender=lambda target, message: sent.append((target, message)),
                activity_gate=lambda target: target in busy, target_exists=lambda _target: True,
                submission_witness=lambda target, _since: any(t == target for t, _m in sent), poll_seconds=0,
                project="pgu")
            before = len(sent)
            with psycopg.connect(listener_url, autocommit=True) as conn:
                listener.refresh_workflow(conn)
                project_completion.run(listener, conn)
                sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                    "WHERE dead_lettered_at IS NULL;")
                listener.process_due_notifications(conn)
            return [m for t, m in sent[before:] if t == "pgu-director:0.0" and "not marked complete" in m]

        def episodes() -> list:
            return json.loads(sql("SELECT coalesce(json_agg(json_build_array(close_reason, notification_id IS NOT NULL, "
                                  "no_anchor, escalated_at IS NOT NULL, user_event_id IS NOT NULL) ORDER BY id), "
                                  "'[]')::text FROM ticket_board.project_idle_episodes;"))

        def user_events() -> list:
            raw = sql("SELECT ticket_board.user_events_after(0, 50)::text;", service_url)
            return [e for e in json.loads(raw)["events"] if e["kind"] == "project_incomplete"]

        # --- the flag ------------------------------------------------------------------------------------------------
        seen["default"] = status()
        roles = [r["name"] for r in cfg["roles"] if r.get("active")]
        seen["roles"] = roles
        seen["true refused at the database"] = {r: as_db(r, "SELECT ticket_board.set_project_completed(true, 'done')")
                                               for r in roles if r != "user"}
        seen["true refused over http"] = {r: write(r, {"completed": True, "reason": "finished"})
                                          for r in ("director", "main", "audit")}
        seen["no reason"] = write("user", {"completed": True, "reason": "  "})
        ticket("PGU-1", "build", "main")  # one ticket in work while the User marks it complete
        seen["user sets"] = write("user", {"completed": True, "reason": "the User says it is finished"})
        seen["again"] = write("user", {"completed": True, "reason": "still finished"})
        seen["main may not reopen"] = write("main", {"completed": False, "reason": "no"})
        seen["main may not reopen, at the database"] = as_db("main", "SELECT ticket_board.set_project_completed(false, 'no')")
        seen["director reopens"] = write("director", {"completed": False, "reason": "more to do"})
        seen["changes"] = json.loads(sql("SELECT coalesce(json_agg(json_build_array(changed_by, completed, reason, active) "
                                         "ORDER BY id), '[]')::text FROM ticket_board.project_completion_changes;"))
        seen["status after"] = status()

        # --- what counts as work ---------------------------------------------------------------------------------
        stages = [s["name"] for s in cfg["stages"]]
        seen["stages"] = stages
        move("PGU-1", "shipped")
        counted = {}
        for n, stage in enumerate(stages, start=10):
            ticket(f"PGU-{n}", stage)
            counted[stage] = int(sql("SELECT (ticket_board.project_work_counts()->>'active')::int;"))
            move(f"PGU-{n}", "shipped")
        seen["counted"] = counted
        ticket("PGU-40", "build", "main")
        sql("BEGIN; SELECT set_config('ticket_board.caller_role', 'director', true); "
            "UPDATE ticket_board.tickets SET manually_controlled = true WHERE id = 'PGU-40'; COMMIT;")
        seen["held counts"] = int(sql("SELECT (ticket_board.project_work_counts()->>'active')::int;"))
        move("PGU-40", "dropped")
        ticket("PGU-41", "icebox")

        # --- the notice --------------------------------------------------------------------------------------------
        settle(10)
        seen["first pass"] = (one_pass(), episodes())  # the spell starts; the grace has not passed
        settle(2)
        seen["after grace"] = (one_pass(), episodes())
        settle(2)
        seen["again later"] = (one_pass(), episodes())
        due_escalation()
        seen["escalated"] = (one_pass(), episodes(), user_events())
        due_escalation()
        settle(40)
        seen["no second escalation"] = (one_pass(), episodes(), len(user_events()))
        ticket("PGU-42", "triage")  # work set up: the spell ends
        seen["work ends it"] = (one_pass(), episodes(), [e["standing"] for e in user_events()])
        move("PGU-42", "shipped")  # the last ticket finishes ...
        settle(0)
        sql("UPDATE ticket_board.project_idle_state SET empty_since = clock_timestamp() - interval '5 minutes';")
        ticket("PGU-43", "triage")  # ... and its successor is filed within the grace
        seen["successor within grace"] = (one_pass(), episodes())
        move("PGU-43", "shipped")
        one_pass()
        sql("UPDATE ticket_board.project_idle_state SET empty_since = clock_timestamp() - interval '5 minutes';")
        seen["moved just now"] = (one_pass(), episodes())  # empty for long enough, but a stage changed within the grace
        settle(2)
        seen["re-armed"] = (one_pass(), episodes())
        ticket("PGU-44", "build", "main")
        one_pass()
        move("PGU-44", "shipped")
        settle(5)
        one_pass()
        busy.add("pgu-director:0.0")
        settle(2)
        seen["held behind a busy pane"] = (one_pass(), episodes(), json.loads(sql(
            "SELECT coalesce(json_agg(dedupe_key ORDER BY id), '[]')::text FROM ticket_board.ticket_notification_queue "
            "WHERE payload->>'kind' = 'project_incomplete' AND claimed_at IS NULL AND dead_lettered_at IS NULL;")))
        seen["completed while queued"] = write("user", {"completed": True, "reason": "it is finished after all"})
        busy.clear()
        seen["withdrawn"] = (one_pass(), episodes())
        settle(60)
        due_escalation()
        seen["suppressed while complete"] = (one_pass(), episodes(), len(user_events()))
        seen["director clears"] = write("director", {"completed": False, "reason": "reopened: one more thing"})
        one_pass()
        settle(2)
        seen["re-armed after clearing"] = (one_pass(), episodes())
        ticket("PGU-45", "owner_review", "user")  # work within the 30 minutes
        due_escalation()
        seen["work within the escalation"] = (one_pass(), episodes(), len(user_events()))
        move("PGU-45", "shipped")
        one_pass()
        settle(2)
        one_pass()
        write("user", {"completed": True, "reason": "complete before the 30 minutes"})
        due_escalation()
        seen["complete within the escalation"] = (one_pass(), episodes(), len(user_events()))
        seen["director told in all"] = len([m for t, m in sent if t == "pgu-director:0.0" and "not marked complete" in m])
        seen["a notice"] = next((m for t, m in sent if t == "pgu-director:0.0" and "not marked complete" in m), "")
        seen["diagnostics"] = json.loads(sql("SELECT (ticket_board.board_diagnostics()->'project')::text;", service_url))
        seen["status end"] = status()
        seen["page"] = browser(base, status)

        # --- SYRD-949: Audit's SYRD-924 survivors -----------------------------------------------------------------
        # A stage the declared workflow does not declare is work: a ticket the board cannot place never reads as empty.
        seen["an undeclared stage is work"] = sql("SELECT ticket_board.project_stage_is_work('nobody_declared_this');")
        seen["a declared terminal stage is not"] = sql("SELECT ticket_board.project_stage_is_work('shipped');")
        write("director", {"completed": False, "reason": "reopened for SYRD-949"})
        one_pass()
        settle(5)
        one_pass()  # a spell, and its notice
        try:
            # The board's own writes never put a ticket there; one left behind (a stage a workflow change dropped, a
            # restore) is placed here with the triggers off for this one statement, as the database superuser.
            sql("BEGIN; SET LOCAL session_replication_role = replica; "
                "UPDATE ticket_board.tickets SET state = 'nobody_declared_this' WHERE id = 'PGU-45'; COMMIT;")
            seen["undeclared ticket placed"] = True
        except AssertionError as exc:
            seen["undeclared ticket placed"] = f"refused: {str(exc)[-160:]}"
        if seen["undeclared ticket placed"] is True:
            seen["a ticket in an undeclared stage"] = (int(sql("SELECT (ticket_board.project_work_counts()->>'active')::int;")),
                                                       one_pass(), episodes()[-1])
            sql("BEGIN; SET LOCAL session_replication_role = replica; "
                "UPDATE ticket_board.tickets SET state = 'shipped' WHERE id = 'PGU-45'; COMMIT;")
            one_pass()
            settle(5)
            one_pass()  # the spell again
        # The escalation waits for the grace too: a ticket that moved between a parking and a terminal stage just now
        # holds it back, though its 30 minutes are up, until the grace has passed again.
        due_escalation()
        move("PGU-41", "dropped")
        seen["due, a move within the grace"] = (one_pass(), episodes()[-1], len(user_events()))
        settle(2)
        seen["due, the grace passed"] = (one_pass(), episodes()[-1], len(user_events()))

        # --- a board with no ticket at all, and the migration on a fresh board ------------------------------------
        fresh = another_board(fixture, cluster, ROOT, "fresh", migrate)
        fresh_listener = fixture.conninfo(cluster.socket_dir, cluster.port, "fresh", "ticket_board_listener")
        seen["fresh default"] = fixture.psql(fresh, "SELECT completed FROM ticket_board.project_completion;").strip()
        idle = lambda: json.loads(fixture.psql(  # noqa: E731
            fresh_listener, "SELECT ticket_board.note_project_idle(60, 1800)::text;").strip())
        idle()
        fixture.psql(fresh, "UPDATE ticket_board.project_idle_state SET empty_since = empty_since - interval '5 minutes';")
        seen["no ticket at all"] = idle()
        fixture.psql(fresh, "UPDATE ticket_board.project_idle_episodes SET escalate_at = clock_timestamp() "
                            "- interval '1 second';")
        seen["no ticket, escalated"] = idle()
        seen["no ticket, queued"] = fixture.psql(fresh, "SELECT count(*) FROM ticket_board.ticket_notification_queue;").strip()

        # --- the migration on an existing board: main's tree, with tickets -------------------------------------------
        before_tree = tree_at(BEFORE, Path(tmp) / "before")
        old = another_board(fixture, cluster, before_tree, "old", migrate)
        old_service = fixture.conninfo(cluster.socket_dir, cluster.port, "old", fixture.SERVICE_ROLE)
        seen["old has none"] = fixture.psql(old, "SELECT to_regclass('ticket_board.project_completion') IS NULL;").strip()
        for tid, state, who in (("PGU-1", "backlog", "director"), ("PGU-2", "done", "director"),
                                ("PGU-3", "in_progress", "main")):
            fixture.seed_postgres_ticket(old, tid, title=tid, state=state, assignee=who, commit_exempt=True)
        migrate(fixture, old, ROOT)
        seen["migrated"] = json.loads(fixture.psql(old_service, "SELECT ticket_board.project_completion_status()::text;").strip())
        seen["migrated tickets"] = fixture.psql(old, "SELECT count(*) FROM ticket_board.tickets;").strip()
        # SYRD-949: on a board with no declared workflow, the Director is refused marking it complete, at the database.
        def old_as(caller: str, statement: str) -> str:
            try:
                return "ok: " + fixture.psql(old_service, f"BEGIN; SELECT set_config('ticket_board.caller_role', "
                                                          f"'{caller}', true); {statement}; COMMIT;").strip()
            except AssertionError as exc:
                return f"refused: {exc}"
        seen["undeclared board"] = fixture.psql(old, "SELECT ticket_board.declared_workflow() IS NULL;").strip()
        seen["undeclared: the Director marks it complete"] = old_as(
            "director", "SELECT ticket_board.set_project_completed(true, 'the Director says so')")
        seen["undeclared: still not complete"] = fixture.psql(old, "SELECT completed FROM ticket_board.project_completion;").strip()
        seen["undeclared: the User marks it complete"] = old_as(
            "user", "SELECT ticket_board.set_project_completed(true, 'the User says so')")
        # SYRD-960: and only the Director may reopen it there: main is refused at the database, the flag kept.
        seen["undeclared: main reopens"] = old_as("main", "SELECT ticket_board.set_project_completed(false, 'main says no')")
        seen["undeclared: still complete"] = fixture.psql(old, "SELECT completed FROM ticket_board.project_completion;").strip()
        seen["undeclared: the Director reopens"] = old_as(
            "director", "SELECT ticket_board.set_project_completed(false, 'the Director reopens it')")
        seen["undeclared: reopened"] = fixture.psql(old, "SELECT completed FROM ticket_board.project_completion;").strip()
        server.shutdown()
        server.server_close()
    return seen


def press(locator) -> bool:
    """Click it within 5 s; a button that never becomes usable is an answer the checks judge, not a crash."""
    try:
        locator.click(timeout=5000)
        return True
    except Exception:  # Playwright's TimeoutError
        return False


def settled(page, condition: str) -> bool:
    """Whether the page reached `condition` within 10 s; not reaching it is an answer the checks judge, not a crash."""
    try:
        page.wait_for_function(condition, timeout=10000)
        return True
    except Exception:  # Playwright's TimeoutError
        return False


def browser(base: str, status) -> dict:
    """The board page, as the User sees it: the header's badge, and the switch sent as the User."""
    from tests.attachment_lightbox_browser_test import load_playwright

    out: dict = {}
    with load_playwright()() as playwright:
        try:
            chromium = playwright.chromium.launch(headless=True)
        except Exception as exc:  # a throwaway HOME has no browsers: the account's own home has them (as router_role's)
            if "Executable doesn't exist" not in str(exc):
                raise
            import pwd
            roots = [Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"])] if os.environ.get("PLAYWRIGHT_BROWSERS_PATH") else []
            roots += [Path.home() / ".cache/ms-playwright", Path(pwd.getpwuid(os.getuid()).pw_dir) / ".cache/ms-playwright"]
            shells = sorted(shell for root in roots for shell in root.glob(
                "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"))
            if not shells:
                raise
            chromium = playwright.chromium.launch(headless=True, executable_path=str(shells[-1]))
        try:
            page = chromium.new_page(viewport={"width": 1280, "height": 900})
            page.goto(base + "/", wait_until="domcontentloaded")
            badge = page.locator("#projectCompleteBadge")
            panel = page.locator("#projectCompletionPanel")
            entry = page.get_by_role("button", name="Project completion")  # under the lanes (SYRD-978)
            entry.wait_for(timeout=10000)
            out["closed at first"] = panel.is_visible()
            press(entry)
            out["complete shown"] = (badge.is_visible(), badge.inner_text(),
                                     panel.locator("[data-project-reopen]").is_enabled(),
                                     panel.locator("[data-project-complete]").is_enabled())
            press(panel.locator("[data-project-reopen]"))
            out["no reason"] = panel.locator(".project-completion-status").inner_text()
            panel.locator("[data-project-reason]").fill("reopened from the page")
            press(panel.locator("[data-project-reopen]"))
            settled(page, "document.getElementById('projectCompleteBadge').hidden === true")
            out["reopened"] = (badge.is_visible(), panel.locator(".project-completion-status").inner_text(),
                               status()["changed_by"], status()["completed"])
            panel.locator("[data-project-reason]").fill("marked complete from the page")
            press(panel.locator("[data-project-complete]"))
            settled(page, "document.getElementById('projectCompleteBadge').hidden === false")
            out["marked"] = (badge.is_visible(), status()["changed_by"], status()["completed"], status()["reason"])
        finally:
            chromium.close()
    return out


def bridge() -> dict:
    sys.path.insert(0, str(ROOT))
    from scripts import user_notify, user_notify_pushover as pushover, user_notify_setup as setup

    out: dict = {}
    event = {"id": 7, "kind": "project_incomplete", "ticket": "", "detail": "since-1796086800-backlog-3-closed-12",
             "key": "project_incomplete:-:7:20261201T120000.000000", "standing": True, "title": ""}
    out["checked"] = user_notify.checked_events({"latest": 7, "events": [event]}, "pgu", "PGU", 0)
    out["with a ticket"] = user_notify.checked_events(
        {"latest": 7, "events": [{**event, "ticket": "PGU-1", "key": "project_incomplete:PGU-1:7:20261201T120000.000000"}]},
        "pgu", "PGU", 0)
    message = pushover.message_for({**event, "project": "pgu"}, link="https://box.tail0.ts.net:23326/")
    out["message"] = {"title": message.title, "body": message.body, "url": message.url, "priority": message.priority}
    out["expected time"] = time.strftime("%H:%M", time.localtime(1796086800))
    out["kinds"] = setup.KINDS
    out["default on"] = setup.DEFAULTS["events"].get("project_incomplete") if hasattr(setup, "DEFAULTS") else None
    return out


def main() -> int:
    for key in [k for k in os.environ if k.startswith(("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL"))]:
        os.environ.pop(key)
    got = scenario()
    roles = got["roles"]
    check(got["default"]["completed"] is False and got["default"]["changed_by"] is None,
          f"every board starts not complete: {got['default']}")
    check(set(got["true refused at the database"]) == set(roles) - {"user"} and all(
        v.startswith("refused") and "only the User marks a project complete" in v
        for v in got["true refused at the database"].values()),
          f"every role, the Director included, is refused marking the project complete by the database itself: "
          f"{got['true refused at the database']}")
    over = got["true refused over http"]
    check("only the User marks a project complete" in over["director"].get("refused", "")
          and all("cannot call set_project_completed" in over[r].get("refused", "") for r in ("main", "audit")),
          f"and through the board: the Director by the database, a role with neither the User's kind nor control by "
          f"the server first: {over}")
    check("refused" in got["no reason"] and "needs a reason" in got["no reason"]["refused"],
          f"a reason is required: {got['no reason']}")
    us = got["user sets"].get("ok", {}).get("project_completion", {})
    check(us.get("completed") is True and us.get("changed") is True and us.get("by") == "user" and us.get("active") == 1,
          f"the User marks it complete, and is told one ticket is still in work: {got['user sets']}")
    check(got["again"].get("ok", {}).get("project_completion", {}).get("changed") is False,
          f"the same again changes nothing: {got['again']}")
    check("cannot call set_project_completed" in got["main may not reopen"].get("refused", "")
          and got["main may not reopen, at the database"].startswith("refused")
          and "only the User or the Director may reopen" in got["main may not reopen, at the database"],
          f"a role without control may not reopen it, at the server or the database: {got['main may not reopen']}, "
          f"{got['main may not reopen, at the database']}")
    dr = got["director reopens"].get("ok", {}).get("project_completion", {})
    check(dr.get("completed") is False and dr.get("changed") is True and dr.get("by") == "director",
          f"the Director may reopen it: {got['director reopens']}")
    check(got["changes"] == [["user", True, "the User says it is finished", 1], ["director", False, "more to do", 1]],
          f"each change recorded: who, what, why, and how much was in work: {got['changes']}")
    check(got["status after"]["completed"] is False and got["status after"]["changed_by"] == "director"
          and got["status after"]["reason"] == "more to do", f"the read shows it: {got['status after']}")
    idle_stages = {"icebox", "shipped", "dropped"}
    check(set(got["counted"]) == set(got["stages"]) and all(
        n == (0 if stage in idle_stages else 1) for stage, n in got["counted"].items()),
          f"parking and terminal stages are not work, by shape under their own names; every other stage is: "
          f"{got['counted']}")
    check(got["held counts"] == 1, "a held ticket in a work stage is work")
    check(got["first pass"] == ([], []), f"the spell starts; nothing before the grace: {got['first pass']}")
    told, eps = got["after grace"]
    check(len(told) == 1 and eps == [[None, True, False, False, False]],
          f"after the grace: one episode and one Director notice: {got['after grace']}")
    notice = got["a notice"]
    check("This project is not marked complete, but no work is set up" in notice and "icebox 1" in notice
          and "shipped" in notice and "dropped 1" in notice and "Only the User can mark the project complete" in notice
          and "within 30 minutes, the User is told" in notice,
          f"it names the counts by the workflow's own stage names, and who marks it complete: {notice}")
    check(got["again later"] == ([], [[None, True, False, False, False]]), f"never twice: {got['again later']}")
    told, eps, events = got["escalated"]
    check(told == [] and eps == [[None, True, False, True, True]] and len(events) == 1
          and events[0]["ticket"] == "" and events[0]["standing"] is True
          and events[0]["detail"].startswith("since-") and "-backlog-1-closed-" in events[0]["detail"],
          f"30 minutes on: one board-wide event for the User's phone, standing, and nothing to the Director: "
          f"{got['escalated']}")
    check(got["no second escalation"] == ([], [[None, True, False, True, True]], 1),
          f"at most one per spell: {got['no second escalation']}")
    told, eps, standing = got["work ends it"]
    check(told == [] and eps == [["work", True, False, True, True]] and standing == [False],
          f"work set up ends the spell, and its event stands no longer: {got['work ends it']}")
    check(got["successor within grace"] == ([], [["work", True, False, True, True]]),
          f"a successor filed within the grace: no notice: {got['successor within grace']}")
    check(got["moved just now"] == ([], [["work", True, False, True, True]]),
          f"a stage change within the grace holds the notice back: {got['moved just now']}")
    told, eps = got["re-armed"]
    check(len(told) == 1 and len(eps) == 2 and eps[1] == [None, True, False, False, False],
          f"a later empty spell is told again: {got['re-armed']}")
    told, eps, queued = got["held behind a busy pane"]
    check(told == [] and len(eps) == 3 and len(queued) == 1, f"a notice held behind a busy pane: {got['held behind a busy pane']}")
    check(got["completed while queued"].get("ok", {}).get("project_completion", {}).get("completed") is True,
          "the User marks it complete while that notice waits")
    told, eps = got["withdrawn"]
    check(told == [] and eps[-1][0] == "completed", f"the waiting notice is withdrawn, never delivered: {got['withdrawn']}")
    check(got["suppressed while complete"][0] == [] and len(got["suppressed while complete"][1]) == 3
          and got["suppressed while complete"][2] == 1,
          f"while complete: nothing, however long: {got['suppressed while complete']}")
    check(got["director clears"].get("ok", {}).get("project_completion", {}).get("completed") is False,
          "the Director reopens it")
    told, eps = got["re-armed after clearing"]
    check(len(told) == 1 and len(eps) == 4, f"reopening re-arms the notice: {got['re-armed after clearing']}")
    told, eps, n = got["work within the escalation"]
    check(told == [] and eps[-1][0] == "work" and eps[-1][3] is False and n == 1,
          f"work within the 30 minutes: no phone message: {got['work within the escalation']}")
    told, eps, n = got["complete within the escalation"]
    check(told == [] and eps[-1][0] == "completed" and eps[-1][3] is False and n == 1,
          f"marked complete within the 30 minutes: no phone message: {got['complete within the escalation']}")
    check(got["director told in all"] == 4, f"one Director notice per spell, and none after an escalation: "
                                            f"{got['director told in all']}")
    d = got["diagnostics"]
    check(set(d) == {"completed", "changed_at", "changed_by", "active", "idle_since", "director_told", "escalated"}
          and d["completed"] is True and d["changed_by"] == "user", f"diagnostics carry the flag: {d}")
    s = got["status end"]
    check(s["available"] is True and s["completed"] is True and len(s["changes"]) == 5 and "PGU-" not in json.dumps(s),
          f"GET /api/project-completion: the flag, its changes, no ticket ids: {s}")
    pg = got["page"]
    check(pg["closed at first"] is False, "the control is closed until its small entry is pressed")
    check(pg["complete shown"] == (True, "Project complete", True, False),
          f"the header says the project is complete, and the User may reopen it: {pg['complete shown']}")
    check("Say why first" in pg["no reason"], f"the page asks for a reason first: {pg['no reason']}")
    check(pg["reopened"][0] is False and pg["reopened"][2:] == ("user", False) and "Not marked complete" in pg["reopened"][1],
          f"the User reopens it from the page: {pg['reopened']}")
    check(pg["marked"] == (True, "user", True, "marked complete from the page"),
          f"and marks it complete from the page, as the User: {pg['marked']}")
    check(got["fresh default"] == "f", "a fresh board: not complete")
    nt = got["no ticket at all"]
    check(nt["episode"] and nt["no_anchor"] is True and not nt["notification"] and got["no ticket, queued"] == "0",
          f"a board with no ticket at all: recorded, nothing to hang a notice on: {nt}")
    check(got["no ticket, escalated"]["escalated"] is True, "and the User is still told")
    # SYRD-949
    check(got["undeclared board"] == "t" and got["undeclared: the Director marks it complete"].startswith("refused: ")
          and "only the User marks a project complete" in got["undeclared: the Director marks it complete"]
          and got["undeclared: still not complete"] == "f",
          f"with no declared workflow, the Director is refused marking it complete, at the database, and told only the "
          f"User may: {got['undeclared: the Director marks it complete'][-200:]}")
    check(got["undeclared: the User marks it complete"].startswith("ok: "),
          f"while the User may: {got['undeclared: the User marks it complete'][-200:]}")
    # SYRD-960
    check(got["undeclared: main reopens"].startswith("refused: ")
          and "only the User or the Director may reopen" in got["undeclared: main reopens"]
          and got["undeclared: still complete"] == "t",
          f"with no declared workflow, main is refused reopening it, at the database, and it stays complete: "
          f"{got['undeclared: main reopens'][-200:]} {got['undeclared: still complete']}")
    check(got["undeclared: the Director reopens"].startswith("ok: ") and got["undeclared: reopened"] == "f",
          f"while the Director may reopen it: {got['undeclared: the Director reopens'][-200:]} {got['undeclared: reopened']}")
    check(got["an undeclared stage is work"] == "t" and got["a declared terminal stage is not"] == "f",
          f"a stage the workflow does not declare counts as work: {got['an undeclared stage is work']}")
    if got["undeclared ticket placed"] is True:
        active, told, last = got["a ticket in an undeclared stage"]
        check(active == 1 and told == [] and last[0] == "work",
              f"a ticket in it is work: the spell ends, no notice: {got['a ticket in an undeclared stage']}")
    else:
        check(False, f"a ticket could not be placed in an undeclared stage: {got['undeclared ticket placed']}")
    told, last, n = got["due, a move within the grace"]
    check(last[0] is None and last[3] is False, f"its 30 minutes up, but a ticket moved within the grace: not yet "
                                               f"escalated: {got['due, a move within the grace']}")
    told, last2, n2 = got["due, the grace passed"]
    check(last2[0] is None and last2[3] is True and n2 == n + 1,
          f"once the grace has passed again, escalated: {got['due, the grace passed']}")
    check(got["old has none"] == "t", "main's board has no flag")
    m = got["migrated"]
    check(m["completed"] is False and m["active"] == 1 and m["backlog"] == 1 and m["closed"] == 1
          and got["migrated tickets"] == "3", f"an existing board, migrated: not complete, its tickets counted: {m}")

    b = bridge()
    check(len(b["checked"][1]) == 1 and b["checked"][1][0]["kind"] == "project_incomplete" and not b["checked"][1][0]["problem"],
          f"the bridge takes the event, board-wide: {b['checked']}")
    msg = b["message"]
    check(msg["title"] == "pgu: Project incomplete" and f"no work set up since {b['expected time']}" in msg["body"]
          and "3 in backlog, 12 closed" in msg["body"] and "mark it complete on its board" in msg["body"]
          and msg["url"] == "https://box.tail0.ts.net:23326/", f"its message, linking the board: {msg}")
    check("project_incomplete" in b["kinds"] and b["default on"] in (True, None), f"a kind the User can turn off: {b['kinds']}")
    print(f"project_completion_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
