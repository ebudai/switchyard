#!/usr/bin/env python3
"""SYRD-1324, in a real browser: a tap on Accept from a phone is not lost when the board draws the panel again.

A production-built board with the shipped workflow and the real server, behind the tailnet stand-in the phone's link
uses (tests/tailscale_serve_standin.py), with Chromium at a phone's size and touch input. Main runs first, from a git
archive of its own scripts, examples and tests, then this tree; the same steps on each:

- a touch that starts on Accept and ends after the board has drawn the ticket's panel again (a board event, or a
  reload) still opens Accept's confirmation, also when a comment has just been added to that ticket;
- a board answer held longer than the confirmation's five-second wait is not a lost tap: Accept appears when the
  answer does, and a tap on it then opens the confirmation;
- what alters the decisions is asked again: a ticket taken from the User loses Accept, and a workflow that renames where
  Accept sends the ticket says the new name in the confirmation.

On main the first loses the tap: the redrawn panel says "Asking the board what you can do..." until the board answers
again, the touch ends on that line, and no confirmation comes.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import fixture_processes  # SYRD-1252: a child that runs this suite dies with it
import signal
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
#: Main's commit this ticket is cut from: the before-run's tree, where a redraw loses the tap.
BEFORE = "3f1a56a1aa13ab6863fa0c8b912e85c55eae4bdd"
PANE_ENV_PREFIXES = ("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL")
LOGIN = "uat-user@example.com"
PHONE = f"login:{LOGIN}@100.101.102.103"
TAILNET_NAME = "board.tail1324.ts.net"
A = "a" * 40
#: What the workflow's stage after User Review is renamed to, part way through.
RENAMED = "Director's own look"
#: Longer than the confirmation's five-second wait for a dialog after a tap.
SLOW_ANSWER_SECONDS = 6.0
#: Where the Accept button is, and whether it is there now (and not behind the line that says the board is asked).
ACCEPT_STATE = """(ticket) => {
  const button = document.querySelector(`[data-uat-panel='${ticket}'] [data-uat-decision='accept']`);
  const loading = document.querySelector(`[data-uat-panel='${ticket}'] [data-uat-loading]`);
  if (!button) return { present: false, loading: !!loading };
  const box = button.getBoundingClientRect();
  return { present: true, loading: !!loading, x: box.left + box.width / 2, y: box.top + box.height / 2 };
}"""
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def scenario(root: Path, prefix: str) -> dict:
    for extra in (str(root), str(root / "tests")):
        if extra not in sys.path:
            sys.path.insert(0, extra)
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    import ticket_board_write_api_test as fixture
    from assigned_implementation_queue_test import build_board, workflow
    from board_ui_user_record import trust_board_ui_users
    from browser_launch import launch as launch_browser
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    from playwright.sync_api import sync_playwright
    from temporary_cluster import temporary_cluster

    from scripts.ticket_board import uat_instructions, ui_delegation
    from scripts.ticket_board import ui_user_identity as identity

    ui_delegation.TRUST_HEADER_ROLES = False  # production: HTTP is the User's
    # This tree's stand-in, by its path, as the tailnet suite does: the same tree's fixtures bring the same scripts.
    spec = importlib.util.spec_from_file_location("tailscale_serve_standin",
                                                  Path(__file__).resolve().parent / "tailscale_serve_standin.py")
    standin_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(standin_module)
    Standin = standin_module.Standin
    out: dict = {}
    # A ticket's board answer waits on its gate: the page's work held back, as a slow board would hold it.
    gates: dict[str, threading.Event] = {}
    answer = ui_delegation.describe

    def gated_describe(handler, ticket_id):
        gate = gates.get(ticket_id)
        if gate is not None:
            gate.wait(10.0)
        return answer(handler, ticket_id)

    ui_delegation.describe = gated_describe
    try:
        with temporary_cluster(prefix=prefix, shutdown="immediate") as cluster, \
                tempfile.TemporaryDirectory(prefix="s1324-tls.") as tls:
            admin = build_board(fixture, cluster, root, "board")
            app = fixture.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
                                         database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board",
                                                                       fixture.SERVICE_ROLE))
            app.apply_workflow(workflow(root), expected_revision=0, dry_run=False, caller_role="director")
            for n in range(1, 6):
                ticket = f"PGU-{n}"
                fixture.seed_postgres_ticket(admin, ticket, title=f"Phone tap {ticket}", state="dat", assignee="director",
                                             needs_audit=True, audit_signoff=True, needs_user_signoff=True, commit_hash=A)
                uat_instructions.perform(app, "set_uat_instructions", {"do_this": "Open the link on the phone.",
                                                                       "you_should_see": "This ticket."},
                                         caller_role="director", ticket_id=ticket)
                app.perform_workflow_action(ticket, "director_dat_sign_off", {}, caller_role="director")
            trust_board_ui_users(cluster.root / "registry", [{"account": "board-ui-user", "uid": 4242424,
                                                              "tailnet_login": LOGIN}])
            identity.TAILNET_PROXY_UIDS = frozenset({os.getuid()})  # the stand-in is this process: production's root
            cert, key = Path(tls) / "cert.pem", Path(tls) / "key.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj",
                            f"/CN={TAILNET_NAME}", "-addext", f"subjectAltName=DNS:{TAILNET_NAME}", "-keyout", str(key),
                            "-out", str(cert)], check=True, capture_output=True, timeout=60)
            servers: list = []

            def start_board(port: int = 0):
                server = fixture.TicketBoardServer(("127.0.0.1", port), app, director_notifier=fixture.QuietNotifier())
                threading.Thread(target=server.serve_forever, daemon=True).start()
                servers.append(server)
                return server

            board = start_board()
            standin = Standin(board.server_port, peer=PHONE, cert=str(cert), key=str(key)).start()
            link = f"https://{TAILNET_NAME}:{standin.server_address[1]}/#ticket="
            try:
                with sync_playwright() as playwright:
                    launch: dict = {"args": [f"--host-resolver-rules=MAP {TAILNET_NAME} 127.0.0.1"]}
                    if Path("/opt/google/chrome/chrome").is_file():
                        launch["executable_path"] = "/opt/google/chrome/chrome"
                    browser = launch_browser(playwright, **launch)
                    phone = {"viewport": {"width": 390, "height": 844}, "is_mobile": True, "has_touch": True,
                             "ignore_https_errors": True}  # the stand-in's certificate is its own
                    errors: list[str] = []

                    def open_link(ticket: str):
                        page = browser.new_context(**phone).new_page()
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        page.goto(link + ticket, wait_until="domcontentloaded")
                        page.locator(f"[data-uat-panel='{ticket}']").wait_for(timeout=15000)
                        return page

                    def accept_at(page, ticket: str) -> dict:
                        return page.evaluate(ACCEPT_STATE, ticket)

                    def settled_accept(page, ticket: str, seconds: float = 30.0) -> dict:
                        end = time.monotonic() + seconds
                        while True:
                            state = accept_at(page, ticket)
                            if (state["present"] and not state["loading"]) or time.monotonic() > end:
                                return state
                            page.wait_for_timeout(50)

                    def confirmation_within(page, seconds: float) -> bool:
                        try:
                            page.locator(".board-ui-dialog").wait_for(timeout=int(seconds * 1000))
                            return True
                        except PlaywrightTimeout:
                            return False

                    def board_shows(page, script: str, value: object) -> None:
                        """Draw the board again until the page holds the change."""
                        page.evaluate("async () => { await requestBoardReload(); }")
                        page.wait_for_function(script, arg=value, timeout=15000)

                    def answered(page, ticket: str) -> dict:
                        """Accept, or its absence, once the panel no longer says the board is being asked."""
                        page.wait_for_function(
                            "(t) => !document.querySelector(`[data-uat-panel='${t}'] [data-uat-loading]`)",
                            arg=ticket, timeout=15000)
                        return accept_at(page, ticket)

                    # 1. The panel is drawn again while the touch is down, as it is and after a comment. The board's
                    # answer for the new panel is held, so it has no Accept at touch-up unless the page kept one.
                    for name, ticket, comment in (("redrawn", "PGU-1", None),
                                                  ("commented", "PGU-3", "One more thing to look at.")):
                        page = open_link(ticket)
                        first = settled_accept(page, ticket)
                        out[f"{name}: accept offered"] = bool(first["present"])
                        out[f"{name}: accept at touch-up"] = first
                        out[f"{name}: confirmation"] = False
                        if first["present"]:
                            gates[ticket] = threading.Event()
                            cdp = page.context.new_cdp_session(page)
                            cdp.send("Input.dispatchTouchEvent", {"type": "touchStart",
                                                                  "touchPoints": [{"x": first["x"], "y": first["y"]}]})
                            if comment:
                                app.update_ticket(ticket, {"comment": {"who": "director", "text": comment}},
                                                  caller_role="director")
                                board_shows(page, "([id, text]) => state.tickets.some((t) => t.id === id && "
                                                  "(t.comments || []).some((c) => c.text === text))", [ticket, comment])
                            else:
                                page.evaluate("async () => { await requestBoardReload(); }")
                            out[f"{name}: accept at touch-up"] = accept_at(page, ticket)
                            cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
                            out[f"{name}: confirmation"] = confirmation_within(page, 5)
                            gates[ticket].set()
                        page.close()

                    # 2. The board's answer is held longer than the confirmation's wait: the tap waits for Accept.
                    gates["PGU-2"] = threading.Event()
                    release = threading.Timer(SLOW_ANSWER_SECONDS, gates["PGU-2"].set)
                    started = time.monotonic()
                    release.start()
                    page = open_link("PGU-2")
                    held = settled_accept(page, "PGU-2")
                    out["answer held: accept present"] = bool(held["present"] and not held["loading"])
                    out["answer held: seconds until accept"] = round(time.monotonic() - started, 1)
                    out["answer held: confirmation"] = False
                    if held["present"]:
                        page.locator("[data-uat-panel='PGU-2'] [data-uat-decision='accept']").tap()
                        out["answer held: confirmation"] = confirmation_within(page, 5)
                    release.cancel()
                    gates["PGU-2"].set()
                    page.close()
                    # 3. The ticket is taken from the User while it stays in User Review: its Accept goes.
                    page = open_link("PGU-4")
                    out["taken: accept offered first"] = bool(settled_accept(page, "PGU-4")["present"])
                    fixture.psql(admin, "SET session_replication_role = replica; UPDATE ticket_board.tickets "
                                        "SET assignee = 'director' WHERE id = 'PGU-4'; "
                                        "SET session_replication_role = origin;")
                    board_shows(page, "(id) => state.tickets.some((t) => t.id === id && t.assignee === 'director')",
                                "PGU-4")
                    out["taken: accept after"] = answered(page, "PGU-4")["present"]
                    page.close()
                    # Given back: the board applies no workflow over a ticket whose stage has no such owner.
                    fixture.psql(admin, "SET session_replication_role = replica; UPDATE ticket_board.tickets "
                                        "SET assignee = 'user' WHERE id = 'PGU-4'; SET session_replication_role = origin;")

                    # 4. The workflow renames where Accept sends the ticket, the ticket itself unchanged. Last, since it
                    # changes every ticket's workflow.
                    page = open_link("PGU-5")
                    settled_accept(page, "PGU-5")
                    renamed = workflow(root)
                    next(s for s in renamed["stages"] if s["name"] == "director_review")["label"] = RENAMED
                    app.apply_workflow(renamed, expected_revision=1, dry_run=False, caller_role="director")
                    board_shows(page, "(label) => state.workflow.stages.some((s) => s.label === label)", RENAMED)
                    # Accept is pressed in the same page task that finds it: the workflow's own board events redraw the
                    # panel, and this step asks what the confirmation says, not whether a tap gets there.
                    page.wait_for_function("""(t) => {
                        const button = document.querySelector(`[data-uat-panel='${t}'] [data-uat-decision='accept']`);
                        if (button) button.click();
                        return !!button;
                    }""", arg="PGU-5", timeout=15000)
                    out["renamed: confirmation says"] = page.locator("[data-board-ui-next]").inner_text()
                    page.close()
                    out["errors"] = list(errors)
                    browser.close()
            finally:
                standin.stop()
                servers[-1].shutdown()
                servers[-1].server_close()
    finally:
        ui_delegation.describe = answer
    return out


def tree_at(commit: str, into: Path) -> Path:
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", commit, "scripts", "examples", "tests"],
                             check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(into, filter="data")
    return into


def run(root: Path, prefix: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(PANE_ENV_PREFIXES)}
    child = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--scenario", str(root), prefix], preexec_fn=fixture_processes.child_dies_with_this_process(signal.SIGTERM),
                           capture_output=True, text=True, timeout=900, stdin=subprocess.DEVNULL,
                           env={**env, "PYTHONDONTWRITEBYTECODE": "1"})
    assert child.returncode == 0, child.stdout[-2000:] + child.stderr[-4000:]
    return json.loads(child.stdout.strip().splitlines()[-1])


def decisions_follow(got: dict) -> None:
    check(got["taken: accept offered first"] and got["taken: accept after"] is False,
          f"a ticket taken from the User loses its Accept: the page asked the board again: {got}")
    check(RENAMED in got["renamed: confirmation says"],
          f"a renamed destination is what the confirmation says: the page asked the board again: {got}")


def before(got: dict) -> None:
    for name in ("redrawn", "commented"):
        check(got[f"{name}: accept offered"], f"main offers the phone Accept, so the lost tap is the page's: {got}")
        lost = got[f"{name}: accept at touch-up"]
        check(got[f"{name}: confirmation"] is False and not lost["present"] and lost["loading"],
              f"main, {name}: the touch ends on 'Asking the board' and is lost: {got}")
    check(got["answer held: confirmation"],
          f"main: a held board answer alone loses no tap: {got}")
    decisions_follow(got)  # main asks every time, so it is never behind


def candidate(got: dict) -> None:
    for name, what in (("redrawn", "drawn again under it"), ("commented", "drawn again with a new comment")):
        check(got[f"{name}: accept offered"], f"the phone is offered Accept at all: {got}")
        check(got[f"{name}: confirmation"],
              f"a touch that starts on Accept opens the confirmation when the panel is {what}: {got}")
    check(got["answer held: accept present"] and got["answer held: seconds until accept"] > 5.0,
          f"a board answer held longer than the confirmation's wait still gives Accept: {got}")
    check(got["answer held: confirmation"],
          f"and a tap on that Accept opens the confirmation: {got}")
    decisions_follow(got)
    check(got["errors"] == [], f"no page errors: {got['errors']}")


def main() -> int:
    if len(sys.argv) == 4 and sys.argv[1] == "--scenario":
        print(json.dumps(scenario(Path(sys.argv[2]), sys.argv[3])))
        return 0
    if os.environ.get("SYRD1324_MUTATION_SKIP_BEFORE") != "1":  # a mutant changes this tree only
        with tempfile.TemporaryDirectory(prefix="syrd1324-browser-before.") as tmp:
            before(run(tree_at(BEFORE, Path(tmp) / "before"), "u1324b"))
    candidate(run(ROOT, "u1324a"))
    print(f"uat_tap_redraw_browser_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
