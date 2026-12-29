#!/usr/bin/env python3
"""SYRD-1179, in a real browser on a real board: the Drain button says Draining while work goes on, turns green and
reads Drained when everyone is idle, turns back when a turn begins, and reads as before once work resumes.

The board, server, listener and role panes are `drain_watch_test`'s: the listener runs its own loop, and the page
refreshes on its own.
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from drain_watch_test import rig  # noqa: E402
import fixture_processes  # noqa: E402

CHECKS = 0
#: The page asks every 15 s; a look, the hold and one refresh fit well inside this.
ONE_REFRESH_MS = 30000


def check(condition: object, detail: object) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def contrast(foreground: list[int], background: list[int]) -> float:
    def light(rgb: list[int]) -> float:
        parts = [c / 255 / 12.92 if c / 255 <= 0.04045 else ((c / 255 + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2]

    high, low = sorted((light(foreground), light(background)), reverse=True)
    return (high + 0.05) / (low + 0.05)


STYLE = """button => {
  const style = getComputedStyle(button), rgb = value => value.match(/[\\d.]+/g).slice(0, 3).map(Number);
  let opacity = 1;
  for (let node = button; node; node = node.parentElement) opacity *= Number(getComputedStyle(node).opacity);
  return { color: rgb(style.color), background: rgb(style.backgroundColor), opacity,
           text: button.textContent, title: button.title, disabled: button.disabled };
}"""


def run_browser() -> None:
    from board_ui_user_record import trust_board_ui_users
    from browser_launch import launch
    from playwright.sync_api import sync_playwright
    from scripts.ticket_board import ui_delegation

    ui_delegation.TRUST_HEADER_ROLES = False  # production: HTTP acts as the User
    with rig() as r:
        registry = r.work / "registry"
        trust_board_ui_users(registry, [{"account": "board-ui-user", "uid": 4242424}], peer_uid=4242424)
        r.fixture.seed_postgres_ticket(r.admin, "PGU-1", title="PGU-1", state="in_progress", assignee="main",
                                       commit_exempt=True)
        r.pane("director")
        r.pane("main", state="busy")
        loop = threading.Thread(target=r.listener.run_forever, daemon=True)
        loop.start()
        try:
            with sync_playwright() as playwright:
                browser = launch(playwright)
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                errors: list[str] = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                with page.expect_response("**/api/work-pause"):
                    page.goto(r.base + "/", wait_until="domcontentloaded")
                button = page.locator('[data-pause-mode="drain"]')
                button.wait_for(state="visible", timeout=10000)
                before = button.evaluate(STYLE)
                check(before["text"] == "Drain" and not before["disabled"], f"without a drain it reads as before: {before}")

                page.locator("[data-pause-reason]").fill("rebooting")
                button.click()

                def shows(word: str, extra: str = "true") -> dict:
                    try:
                        page.wait_for_function(
                            "([word, extra]) => { const b = document.querySelector('[data-pause-mode=\"drain\"]'); "
                            "return b.textContent === word && eval(extra); }", arg=[word, extra], timeout=ONE_REFRESH_MS)
                    except Exception:
                        check(False, f"the button never read {word}: {button.evaluate(STYLE)}; {r.drain()}")
                    return button.evaluate(STYLE)

                draining = shows("Draining", "b.title.includes('main on PGU-1: in a turn since')")
                check(draining["disabled"] and draining["background"] != [26, 127, 55],
                      f"draining is not green, and the tooltip names who is working: {draining}")

                r.turn("main", "idle")
                drained = shows("Drained")
                ratio = contrast(drained["color"], drained["background"])
                check(drained["background"] == [26, 127, 55] and drained["color"] == [255, 255, 255],
                      f"Drained is green: {drained}")
                check(ratio >= 4.5 and drained["opacity"] == 1, f"and readable, {ratio:.2f}:1: {drained}")
                check(drained["title"] == "Drained: everyone is idle.", f"the tooltip says so: {drained}")

                r.turn("main", "busy")
                again = shows("Draining", "b.title.includes('main on PGU-1')")
                check(again["background"] != [26, 127, 55], f"a new turn turns it back, and not green: {again}")

                r.turn("main", "idle")
                shows("Drained")
                page.locator("[data-pause-resume]").click()
                resumed = shows("Drain")
                check(resumed["title"] == before["title"] and resumed["background"] == before["background"]
                      and resumed["color"] == before["color"] and not resumed["disabled"],
                      f"resumed, the button is as it was: {before} {resumed}")
                check(not errors, f"no page errors: {errors}")
                browser.close()
        finally:
            r.listener.stop_event.set()
            r.sql("SELECT pg_notify('ticket_board_state_transition', '');")
            loop.join(30)


def main() -> int:
    run_browser()
    print(f"drain_button_browser_test: OK ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
