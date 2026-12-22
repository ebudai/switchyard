#!/usr/bin/env python3
"""SYRD-1038, in a real browser: the User's autonomous mode toggle on the board page.

A production-built PostgreSQL board, the real server (HTTP acts as the User only),
the real notify listener (injected sender), and Chromium driving the real board page:

* loads with autonomous mode OFF: banner hidden, pill "Off", switch `aria-checked="false"`;
* clicking the switch without a reason refuses locally and writes nothing;
* entering a reason and clicking the switch turns autonomous mode ON as the User:
  banner appears naming the User, reason, and released ticket; switch becomes `aria-checked="true"`
  ("Turn off"); the implementer in `director_review` is released and their next queued ticket wakes;
  audit records `user`, timestamp, and reason;
* clicking the switch again turns autonomous mode OFF: banner hides, switch returns to
  `aria-checked="false"` ("Turn on"), the released ticket keeps its sticky release, and the
  Director receives ONE return summary notice;
* on an older board whose `/api/autonomous-mode` answers `{available: false}`, the panel hides cleanly.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def run_browser() -> None:
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    import ticket_board_write_api_test as fixture
    from assigned_implementation_queue_test import build_board, workflow
    from autonomous_mode_test import init_commit_repo
    from board_ui_user_record import trust_board_ui_users
    from playwright.sync_api import sync_playwright
    from scripts.ticket_board import ui_delegation
    from scripts.ticket_board.notify_listener import TicketBoardNotifyListener
    from temporary_cluster import temporary_cluster

    ui_delegation.TRUST_HEADER_ROLES = False  # production: HTTP acts as the User
    with temporary_cluster(prefix="b1038", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="b1038-repo.") as repo_tmp:
        repo, base_sha, cand_sha, _ = init_commit_repo(Path(repo_tmp))
        admin = build_board(fixture, cluster, ROOT, "board")
        service_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
        listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        app = fixture.TicketBoardApp(
            cluster.root / "frames",
            cluster.root / "assets",
            project="pgu",
            ticket_prefix="PGU",
            database_url=service_url,
            commit_git_dir=repo,
        )
        app.apply_workflow(workflow(ROOT), expected_revision=0, dry_run=False, caller_role="director")

        def sql(statement: str) -> str:
            return fixture.psql(admin, statement).strip()

        # T1 in director_review holding main; T2 queued behind T1 for main.
        t1 = app.create_ticket(
            title="Waiting in Director review",
            body="Candidate ready",
            screenshot=None,
            assignee="director",
            needs_user_signoff=False,
            needs_audit=True,
            needs_inspection=False,
            caller_role="director",
        )["id"]
        app.perform_workflow_action(t1, "route", {"assignee": "main"}, caller_role="director")
        t2 = app.create_ticket(
            title="Queued behind T1",
            body="Next work",
            screenshot=None,
            assignee="director",
            needs_user_signoff=False,
            needs_audit=True,
            needs_inspection=False,
            caller_role="director",
        )["id"]
        app.perform_workflow_action(t2, "route", {"assignee": "main"}, caller_role="director")
        app.perform_workflow_action(t1, "submit_to_audit", {"commit_hash": cand_sha}, caller_role="main")
        app.perform_workflow_action(t1, "audit_sign_off", {}, caller_role="audit")
        check(app.get_ticket(t1)["state"] == "director_review", "T1 is in director_review")
        check(sql("SELECT ticket_board.ticket_current_reserved_ticket('main');") == t1,
              f"before toggle, main is held by {t1}")

        registry = cluster.root / "registry"
        trust_board_ui_users(registry, [{"account": "board-ui-user", "uid": 4242424}], peer_uid=4242424)
        server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
        threading.Thread(target=server.serve_forever, daemon=True).start()
        sent: list[tuple[str, str]] = []
        listener = TicketBoardNotifyListener(
            conninfo=listener_url,
            sender=lambda target, message: sent.append((target, message)),
            activity_gate=lambda _target: False,
            target_exists=lambda _target: True,
            submission_witness=lambda target, _since: any(t == target for t, _m in sent),
            poll_seconds=0,
            project="pgu",
        )

        def drain() -> None:
            import psycopg

            with psycopg.connect(listener_url, autocommit=True) as conn:
                listener.refresh_workflow(conn)
                for _ in range(20):
                    if not listener.process_due_notifications(conn):
                        break
        try:
            with sync_playwright() as playwright:
                launch: dict = {"headless": True}
                if Path("/opt/google/chrome/chrome").is_file():
                    launch["executable_path"] = "/opt/google/chrome/chrome"
                browser = playwright.chromium.launch(**launch)
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                errors: list[str] = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                with page.expect_response("**/api/autonomous-mode"):
                    page.goto(f"http://127.0.0.1:{server.server_port}/", wait_until="domcontentloaded")
                page.locator("#autonomousModePanel").wait_for(state="visible", timeout=10000)

                toggle = page.locator("[data-autonomous-toggle]")
                reason = page.locator("[data-autonomous-reason]")
                pill = page.locator("[data-autonomous-pill]")
                banner = page.locator("#autonomousModeBanner")
                status = page.locator(".autonomous-mode-status")

                # Initial state: OFF.
                check(toggle.get_attribute("aria-checked") == "false", "initial switch is unchecked")
                check(pill.text_content() == "Off", f"initial pill says Off: {pill.text_content()}")
                check(banner.is_hidden(), "banner hidden while off")

                # Empty reason -> local refusal, stays OFF.
                toggle.click()
                check("Say why first" in (status.text_content() or ""),
                      f"empty reason refused locally: {status.text_content()}")
                check(toggle.get_attribute("aria-checked") == "false", "stays off on missing reason")

                # User fills reason and toggles ON.
                reason.fill("Director out of Claude quota overnight")
                with page.expect_response("**/api/tickets/actions/set_autonomous_mode"):
                    toggle.click()
                page.wait_for_function(
                    "() => document.querySelector('[data-autonomous-toggle]')?.getAttribute('aria-checked') === 'true'",
                    timeout=10000,
                )
                check(pill.text_content() == "On", f"pill says On: {pill.text_content()}")
                check(banner.is_visible(), "banner visible while on")
                banner_text = banner.text_content() or ""
                check("Autonomous mode: ON" in banner_text and "user" in banner_text
                      and "Director out of Claude quota overnight" in banner_text and t1 in banner_text,
                      f"banner explains state, attribution, reason, and released ticket: {banner_text}")
                check(sql("SELECT ticket_board.ticket_current_reserved_ticket('main');") == t2,
                      f"toggle ON released main from {t1} to {t2}")

                # Drain notifications: main woken for T2, Director got nothing while on.
                drain()
                check(any(tgt == "pgu-main:0.0" and t2 in msg for tgt, msg in sent),
                      f"main woken for {t2}: {sent}")
                check(not any(tgt == "pgu-director:0.0" for tgt, _ in sent),
                      f"Director not flooded while on: {sent}")
                sent.clear()

                # User toggles OFF from the UI!
                reason.fill("Director quota restored")
                with page.expect_response("**/api/tickets/actions/set_autonomous_mode"):
                    toggle.click()
                page.wait_for_function(
                    "() => document.querySelector('[data-autonomous-toggle]')?.getAttribute('aria-checked') === 'false'",
                    timeout=10000,
                )
                check(pill.text_content() == "Off", f"pill back to Off: {pill.text_content()}")
                check(banner.is_hidden(), "banner hidden after turn-off")
                # Sticky release: main stays on T2!
                check(sql("SELECT ticket_board.ticket_current_reserved_ticket('main');") == t2,
                      f"sticky after UI turn-off: main stays on {t2}")
                # Audit recorded both User writes.
                audit = json.loads(sql(
                    "SELECT jsonb_agg(jsonb_build_object('actor', actor, 'enabled', enabled, 'reason', reason) ORDER BY id) "
                    "FROM ticket_board.autonomous_mode_audit;"
                ))
                check(len(audit) == 2 and audit[0]["actor"] == "user" and audit[0]["enabled"] is True
                      and audit[1]["actor"] == "user" and audit[1]["enabled"] is False
                      and audit[1]["reason"] == "Director quota restored",
                      f"audit recorded both UI writes: {audit}")
                # Director gets ONE summary notice!
                drain()
                dir_msgs = [msg for tgt, msg in sent if tgt == "pgu-director:0.0"]
                check(len(dir_msgs) == 1 and t1 in dir_msgs[0] and cand_sha in dir_msgs[0] and base_sha in dir_msgs[0],
                      f"Director received one summary notice with candidate & base: {dir_msgs}")

                # Graceful hide on an older board returning available=false.
                older_page = browser.new_page(viewport={"width": 1280, "height": 900})
                older_page.on("pageerror", lambda error: errors.append(str(error)))
                older_page.route("**/api/autonomous-mode", lambda route: route.fulfill(json={"available": False}))
                with older_page.expect_response("**/api/autonomous-mode"):
                    older_page.goto(f"http://127.0.0.1:{server.server_port}/", wait_until="domcontentloaded")
                time.sleep(0.2)
                check(older_page.locator("#autonomousModeWrap").is_hidden(),
                      "panel hidden cleanly when board reports available=false")

                check(not errors, f"no pageerrors in Chromium: {errors}")
                browser.close()
        finally:
            server.shutdown()
            server.server_close()


def main() -> int:
    run_browser()
    print(f"autonomous_mode_browser_test: OK ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
