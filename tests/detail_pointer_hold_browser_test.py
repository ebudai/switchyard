#!/usr/bin/env python3
"""SYRD-1330, in a real browser: a mouse click on the open ticket is not lost when the page draws the ticket again.

A production-built board with the shipped workflow and the real server, Chromium with a mouse, as a person at a desk
uses it. Main runs first, from a git archive of its own scripts, examples and tests, then this tree; the same steps on
each. A redraw of the open ticket is forced between the mouse button's press and its release (the page's own
`requestBoardReload()`), and then:

- Save Complexity: one save is sent, as one click;
- Accept in the User's UAT panel: its confirmation opens;
- a ticket taken from the User while the button is down: after the release the panel shows the new state, and Accept
  is not sent;
- a press that ends in `pointercancel` or in a lost window still gets the redraw, and so does a drag that selects text;
- a press that never comes up does not hold the redraw for good.

On main the first two lose the click: the browser sends none when the pressed button has been replaced. The
remaining cases hold on main as well, and keep the candidate honest.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

import fixture_processes  # SYRD-1252: a child that runs this suite dies with it

ROOT = Path(__file__).resolve().parents[1]
#: Main's commit this ticket is cut from: the before-run's tree, where a redraw loses the click.
BEFORE = "71abef82dba4dac2e511b710d3c3648862b46803"
PANE_ENV_PREFIXES = ("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL")
A = "a" * 40
#: A press the page waits out in the candidate: the limit in frontend_script_detail.py, and a margin on top.
PAST_HOLD_LIMIT_SECONDS = 15.0
CHECKS = 0

COMPLEXITY_BUTTON = "#detailContent [data-complexity-panel] button"
SAVE_REQUESTS = "/actions/set_complexity"
ACCEPT_BUTTON = "[data-uat-panel='{ticket}'] [data-uat-decision='accept']"
#: The title the page shows in the open ticket's title field, as it is drawn now.
TITLE = "(expected) => document.querySelector(\"#detailContent input[placeholder='Short issue title']\")?.value === expected"
#: The button's centre on the screen, from the page's own layout.
CENTRE = """(selector) => {
  const el = document.querySelector(selector);
  if (!el) return null;
  const box = el.getBoundingClientRect();
  return { x: box.left + box.width / 2, y: box.top + box.height / 2 };
}"""
#: The page's own redraw of the open ticket, as the board's event would draw it.
RELOAD = "async () => { await requestBoardReload(); }"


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
    from playwright.sync_api import sync_playwright
    from temporary_cluster import temporary_cluster

    from browser_waits import NO_LIVE_UPDATES  # SYRD-1336: no event stream, so only the suite's own redraws happen

    from scripts.ticket_board import uat_instructions, ui_delegation

    ui_delegation.TRUST_HEADER_ROLES = False  # production: HTTP is the User's
    out: dict = {}
    with temporary_cluster(prefix=prefix, shutdown="immediate") as cluster:
        admin = build_board(fixture, cluster, root, "board")
        app = fixture.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
                                     database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board",
                                                                   fixture.SERVICE_ROLE))
        app.apply_workflow(workflow(root), expected_revision=0, dry_run=False, caller_role="director")

        def sql(statement: str) -> str:
            return fixture.psql(admin, statement).strip()

        for n in range(1, 4):
            ticket = f"PGU-{n}"
            fixture.seed_postgres_ticket(admin, ticket, title=f"Press and hold {ticket}", state="dat",
                                         assignee="director", needs_audit=True, audit_signoff=True,
                                         needs_user_signoff=True, commit_hash=A)
            uat_instructions.perform(app, "set_uat_instructions", {"do_this": "Open the board.",
                                                                   "you_should_see": "This ticket."},
                                     caller_role="director", ticket_id=ticket)
            app.perform_workflow_action(ticket, "director_dat_sign_off", {}, caller_role="director")
        # PGU-3 is in User Review for the Accept cases; PGU-1 is the ticket the page opens for Save Complexity.
        # PGU-2 is taken from the User in its case, and PGU-3 keeps its Accept for the drag and cancel cases.
        trust_board_ui_users(cluster.root / "registry", [{"account": "board-ui-user", "uid": 4242424}],
                             peer_uid=4242424)
        server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as playwright:
                browser = launch_browser(playwright)
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.add_init_script(NO_LIVE_UPDATES)  # the redraws here are the ones this suite asks for
                errors: list[str] = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                saves: list[str] = []
                page.on("request", lambda request: saves.append(request.url)
                        if request.url.endswith(SAVE_REQUESTS) else None)
                accepts: list[str] = []
                page.on("request", lambda request: accepts.append(request.url)
                        if request.method == "POST" and "/actions/" in request.url else None)
                page.goto(f"http://127.0.0.1:{server.server_port}/", wait_until="domcontentloaded")
                page.locator(".card-id", has_text="PGU-1").first.wait_for(timeout=15000)

                def open_ticket(ticket: str) -> None:
                    page.evaluate("(id) => openDetail(id)", ticket)
                    page.wait_for_function("(id) => state.selectedId === id && !state.loadInFlight", arg=ticket,
                                           timeout=15000)

                def press(selector: str) -> tuple[float, float]:
                    page.locator(selector).first.scroll_into_view_if_needed()
                    point = page.evaluate(CENTRE, selector)
                    assert point is not None, f"nothing to press at {selector}"
                    page.mouse.move(point["x"], point["y"])
                    page.mouse.down()
                    return point["x"], point["y"]

                def drawn_node():
                    return page.locator("#detailContent .detail-box").element_handle()

                def dialog_opened(seconds: float = 5.0) -> bool:
                    try:
                        page.locator(".board-ui-dialog").wait_for(timeout=int(seconds * 1000))
                        return True
                    except Exception:  # noqa: BLE001 - no dialog within the wait is the answer
                        return False

                def redrawn_within(node, seconds: float) -> bool:
                    """Whether the detail box the page drew before the press has been drawn again within the wait."""
                    try:
                        page.wait_for_function("(old) => !old.isConnected", arg=node, timeout=int(seconds * 1000))
                        return True
                    except Exception:  # noqa: BLE001 - still the box drawn before the press is the answer
                        return False

                def settle() -> None:
                    page.wait_for_function("() => !state.loadInFlight && !state.loadQueued", timeout=15000)

                # 1. Save Complexity: the page is drawn again while the button is down, then the button is released.
                open_ticket("PGU-1")
                before_save = len(saves)
                press(COMPLEXITY_BUTTON)
                page.evaluate(RELOAD)
                page.mouse.up()
                page.wait_for_timeout(1500)
                settle()
                out["save: requests"] = len(saves) - before_save

                # 2. Accept in the User's UAT panel: PGU-3 in User Review, drawn again while the mouse button is down.
                open_ticket("PGU-3")
                page.locator(ACCEPT_BUTTON.format(ticket="PGU-3")).wait_for(timeout=15000)
                press(ACCEPT_BUTTON.format(ticket="PGU-3"))
                page.evaluate(RELOAD)
                page.mouse.up()
                out["accept: confirmation"] = dialog_opened()
                if out["accept: confirmation"]:
                    page.locator(".board-ui-dialog button", has_text="Cancel").first.click()
                page.wait_for_timeout(300)
                settle()

                # 3. A press that ends in pointercancel, and one that ends in a lost window: the redraw still comes.
                for name, event in (("cancel", "pointercancel"), ("blur", "blur")):
                    open_ticket("PGU-3")
                    node = drawn_node()
                    press(ACCEPT_BUTTON.format(ticket="PGU-3"))
                    page.evaluate(RELOAD)
                    # The window loses the press while the button is still down: the redraw comes before any release.
                    if event == "blur":
                        page.evaluate("() => window.dispatchEvent(new Event('blur'))")
                    else:
                        page.evaluate("() => window.dispatchEvent(new PointerEvent('pointercancel', { pointerType: 'mouse' }))")
                    out[f"{name}: redrawn without release"] = redrawn_within(node, 5)
                    page.mouse.up()
                    settle()

                # 4. A drag that selects text in the ticket while the page is drawn again: the page shows the newest state.
                open_ticket("PGU-3")
                detail_box = page.locator("#detailContent .detail-box").bounding_box()
                start_x, start_y = detail_box["x"] + 12, detail_box["y"] + 12
                page.mouse.move(start_x, start_y)
                page.mouse.down()
                page.mouse.move(start_x + 240, start_y + 40, steps=6)
                fixture.psql(admin, "SET session_replication_role = replica; UPDATE ticket_board.tickets "
                                    "SET title = 'Dragged across PGU-3' WHERE id = 'PGU-3'; "
                                    "SET session_replication_role = origin;")
                page.evaluate(RELOAD)
                page.mouse.move(start_x + 300, start_y + 60, steps=2)
                page.mouse.up()
                page.wait_for_timeout(300)
                settle()
                out["drag: newest title shown"] = bool(page.evaluate(TITLE, "Dragged across PGU-3"))

                # 5. A ticket taken from the User while its Accept button is held down: the new state is shown at the
                # release, and nothing is accepted.
                open_ticket("PGU-2")
                page.locator(ACCEPT_BUTTON.format(ticket="PGU-2")).wait_for(timeout=15000)
                accepts_before = len(accepts)
                node = drawn_node()
                press(ACCEPT_BUTTON.format(ticket="PGU-2"))
                fixture.psql(admin, "SET session_replication_role = replica; UPDATE ticket_board.tickets "
                                    "SET assignee = 'director' WHERE id = 'PGU-2'; "
                                    "SET session_replication_role = origin;")
                page.evaluate(RELOAD)
                page.mouse.up()
                page.wait_for_timeout(1500)
                settle()
                out["taken: redrawn"] = not page.evaluate("(old) => old.isConnected", node)
                out["taken: accept after release"] = page.locator(ACCEPT_BUTTON.format(ticket="PGU-2")).count()
                out["taken: accept sent"] = len(accepts) - accepts_before
                out["taken: ticket accepted"] = sql("SELECT user_signoff FROM ticket_board.tickets WHERE id='PGU-2';")
                if dialog_opened(1.0):
                    page.locator(".board-ui-dialog button", has_text="Cancel").first.click()

                # 6. A press that never comes up: the page is drawn again within the wait's limit, so the redraw is not held.
                open_ticket("PGU-1")
                node = drawn_node()
                press(COMPLEXITY_BUTTON)
                page.evaluate(RELOAD)
                started = time.monotonic()
                out["held: redrawn"] = redrawn_within(node, PAST_HOLD_LIMIT_SECONDS)
                out["held: seconds until drawn"] = round(time.monotonic() - started, 1) if out["held: redrawn"] else None
                page.mouse.up()
                settle()

                # 7. A touch is not held: as SYRD-1324 left it, the panel is drawn again while the finger is down, and the
                # tap on Accept that follows still opens the confirmation.
                touch_context = browser.new_context(viewport={"width": 1280, "height": 900}, has_touch=True)
                touch_context.add_init_script(NO_LIVE_UPDATES)
                touch = touch_context.new_page()
                touch.on("pageerror", lambda error: errors.append(str(error)))
                touch.goto(f"http://127.0.0.1:{server.server_port}/", wait_until="domcontentloaded")
                touch.locator(".card-id", has_text="PGU-1").first.wait_for(timeout=15000)
                touch.evaluate("(id) => openDetail(id)", "PGU-3")
                touch.locator(ACCEPT_BUTTON.format(ticket="PGU-3")).wait_for(timeout=15000)
                point = touch.evaluate(CENTRE, ACCEPT_BUTTON.format(ticket="PGU-3"))
                touch_node = touch.locator("#detailContent .detail-box").element_handle()
                cdp = touch_context.new_cdp_session(touch)
                cdp.send("Input.dispatchTouchEvent", {"type": "touchStart",
                                                      "touchPoints": [{"x": point["x"], "y": point["y"]}]})
                touch.evaluate(RELOAD)
                try:
                    touch.wait_for_function("(old) => !old.isConnected", arg=touch_node, timeout=3000)
                    out["touch: redrawn while down"] = True
                except Exception:  # noqa: BLE001 - a touch held back is this check failing
                    out["touch: redrawn while down"] = False
                cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
                try:
                    touch.locator(".board-ui-dialog").wait_for(timeout=5000)
                    out["touch: confirmation"] = True
                except Exception:  # noqa: BLE001 - no confirmation is this check failing
                    out["touch: confirmation"] = False
                touch_context.close()

                out["errors"] = list(errors)
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
    return out


def tree_at(commit: str, into: Path) -> Path:
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", commit, "scripts", "examples", "tests"],
                             check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(into, filter="data")
    return into


def run(root: Path, prefix: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(PANE_ENV_PREFIXES)}
    child = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--scenario", str(root), prefix],
                           preexec_fn=fixture_processes.child_dies_with_this_process(signal.SIGTERM),
                           capture_output=True, text=True, timeout=900, stdin=subprocess.DEVNULL,
                           env={**env, "PYTHONDONTWRITEBYTECODE": "1"})
    assert child.returncode == 0, child.stdout[-2000:] + child.stderr[-4000:]
    return json.loads(child.stdout.strip().splitlines()[-1])


def held_for_the_rest(got: dict) -> None:
    """Cases main gets right too: they hold on both trees, so the candidate is not merely quicker to give up."""
    check(got["cancel: redrawn without release"], f"a press ended by pointercancel gets its redraw: {got}")
    check(got["blur: redrawn without release"], f"a press ended by a lost window gets its redraw: {got}")
    check(got["drag: newest title shown"], f"a drag that selects text shows the newest state: {got}")
    check(got["taken: accept sent"] == 0 and got["taken: ticket accepted"] in ("f", "false", ""),
          f"a ticket taken from the User is not accepted by the stale button: {got}")
    check(got["errors"] == [], f"no page errors: {got['errors']}")


def before(got: dict) -> None:
    check(got["save: requests"] == 0,
          f"main loses the Save Complexity click when the page is drawn between press and release: {got}")
    check(not got["accept: confirmation"],
          f"main loses the Accept click the same way: {got}")
    held_for_the_rest(got)


def candidate(got: dict) -> None:
    check(got["save: requests"] == 1,
          f"Save Complexity is clicked once when the page is drawn between press and release: {got}")
    check(got["accept: confirmation"],
          f"Accept opens its confirmation when the page is drawn between press and release: {got}")
    check(got["held: redrawn"],
          f"a press that never comes up does not hold the redraw for good: {got}")
    check(got["touch: redrawn while down"],
          f"a touch is not held: the panel is drawn again while the finger is down, as SYRD-1324 left it: {got}")
    check(got["touch: confirmation"], f"a tap on Accept after such a redraw still opens the confirmation: {got}")
    check(got["held: seconds until drawn"] is not None and got["held: seconds until drawn"] <= PAST_HOLD_LIMIT_SECONDS,
          f"the redraw of a press never released came within the limit: {got}")
    held_for_the_rest(got)


def main() -> int:
    if len(sys.argv) == 4 and sys.argv[1] == "--scenario":
        print(json.dumps(scenario(Path(sys.argv[2]), sys.argv[3])))
        return 0
    if os.environ.get("SYRD1330_MUTATION_SKIP_BEFORE") != "1":  # a mutant changes this tree only
        with tempfile.TemporaryDirectory(prefix="syrd1330-browser-before.") as tmp:
            before(run(tree_at(BEFORE, Path(tmp) / "before"), "u1330b"))
    candidate(run(ROOT, "u1330a"))
    print(f"detail_pointer_hold_browser_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
