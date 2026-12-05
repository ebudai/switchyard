#!/usr/bin/env python3
"""SYRD-978, in a real browser: the project-completion control is small and under the lanes, not a panel above them.

The User: "it should be small and out of the way, not on top of everything else". SYRD-924 put its reason field and two
buttons in a row of their own above the board's lanes. Now a small "Project completion..." button in a footer under the
lanes opens them in a popover.

The real page, served by the real server with the stage-strip suite's board (tall lanes, a strip wider than the window),
in Chromium at desktop and phone widths; only `GET /api/project-completion` is answered here. Main (BEFORE) runs first,
from a git archive, then this tree. What the buttons do is project_completion_test's, against a real board.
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
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BEFORE = "9ab72c31bd7bb3eac81ec460479f40f208308dfb"
PANE_ENV_PREFIXES = ("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL")
#: Desktop widths, either side of where the lanes stop stacking (900px), and a phone.
VIEWPORTS = [(2560, 1440), (1440, 900), (901, 900), (900, 900), (390, 844)]
STATE = {"available": True, "completed": False, "active": 5, "changed_by": "", "changed_at": "", "reason": "", "idle": {}}
CHECKS = 0

#: Boxes in the window, and what of the control a person can see.
MEASURE = """
() => {
  const box = (e) => { if (!e || !e.getClientRects().length) return null;
    const r = e.getBoundingClientRect(); return {left: r.left, right: r.right, top: r.top, bottom: r.bottom}; };
  const panel = document.getElementById('projectCompletionPanel');
  const entry = document.querySelector('[popovertarget="projectCompletionPanel"]');
  const board = document.getElementById('board');
  return {iw: innerWidth, ih: innerHeight, docW: document.documentElement.scrollWidth,
          docH: document.documentElement.scrollHeight,
          panel: box(panel), entry: box(entry), strip: box(document.getElementById('boardScroll')), board: box(board),
          pause: box(document.getElementById('workPausePanel')),
          after: Boolean(board.compareDocumentPosition(panel) & Node.DOCUMENT_POSITION_FOLLOWING),
          focus: document.activeElement === entry ? 'entry' : (document.activeElement.dataset.projectReason === undefined ? '' : 'reason'),
          reachable: ['[data-project-reason]', '[data-project-complete]'].map((q) => {
            const e = panel.querySelector(q), r = e.getBoundingClientRect();
            return document.elementFromPoint((r.left + r.right) / 2, (r.top + r.bottom) / 2) === e; })};
}
"""


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def scenario(root: Path, shots: Path | None = None) -> dict:
    sys.path[:0] = [str(root), str(root / "tests")]
    from board_column_containment_browser_test import ContainmentBoardApp, QuietNotifier, load_playwright
    from board_stage_strip_browser_test import COLUMNS, tickets
    from router_role_browser_test import launch
    from scripts.ticket_board.server import TicketBoardServer

    class Board(ContainmentBoardApp):
        def snapshot(self) -> dict:
            return {**super().snapshot(), "states": [key for key, _ in COLUMNS],
                    "columns": [{"key": key, "label": label} for key, label in COLUMNS]}

    out: dict = {"errors": []}
    with tempfile.TemporaryDirectory(prefix="completion-place.") as tmp:
        (Path(tmp) / "f").mkdir()
        (Path(tmp) / "a").mkdir()
        app = Board(Path(tmp) / "f", Path(tmp) / "a")
        app.tickets = tickets(app.ticket)
        server = TicketBoardServer(("127.0.0.1", 0), app, director_notifier=QuietNotifier())
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with load_playwright()() as playwright:
                browser = launch(playwright)

                def open_page(width: int, height: int, state: dict) -> object:
                    page = browser.new_context(viewport={"width": width, "height": height}).new_page()
                    page.on("pageerror", lambda error: out["errors"].append(str(error)))
                    page.route("**/api/project-completion", lambda route: route.fulfill(json=state))
                    with page.expect_response("**/api/project-completion"):
                        page.goto(f"http://127.0.0.1:{server.server_port}/", wait_until="domcontentloaded")
                    page.wait_for_function("() => document.querySelectorAll('.card').length > 0")
                    page.wait_for_timeout(200)
                    return page

                def shot(page: object, name: str) -> None:
                    if shots:
                        page.screenshot(path=str(shots / f"{name}.png"))

                for width, height in VIEWPORTS:
                    page = open_page(width, height, STATE)
                    got = out[f"{width}x{height}"] = {"loaded": page.evaluate(MEASURE)}
                    shot(page, f"{width}-top")
                    if got["loaded"]["entry"]:
                        entry = page.locator('[popovertarget="projectCompletionPanel"]')
                        entry.scroll_into_view_if_needed()
                        got["at entry"] = page.evaluate(MEASURE)
                        shot(page, f"{width}-entry")
                        entry.focus()
                        page.keyboard.press("Enter")
                        got["opened"] = page.evaluate(MEASURE)
                        shot(page, f"{width}-open")
                        page.keyboard.press("Tab")
                        got["tabbed"] = page.evaluate(MEASURE)["focus"]
                        page.keyboard.press("Escape")
                        got["escaped"] = page.evaluate(MEASURE)
                        entry.click()
                        got["clicked"] = page.evaluate(MEASURE)["panel"] is not None
                        page.mouse.click(5, 5)
                        got["clicked away"] = page.evaluate(MEASURE)["panel"] is None
                    page.context.close()
                page = open_page(1440, 900, {"available": False})
                out["unavailable"] = page.evaluate(MEASURE)
                page.context.close()
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
    return out


def run(root: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(PANE_ENV_PREFIXES)}
    child = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--scenario", str(root)], capture_output=True,
                           text=True, stdin=subprocess.DEVNULL, env={**env, "PYTHONDONTWRITEBYTECODE": "1"}, check=False)
    assert child.returncode == 0, f"the scenario ran in {root}: " + child.stdout[-2000:] + child.stderr[-4000:]
    return json.loads(child.stdout.strip().splitlines()[-1])


def before(got: dict) -> None:
    for width, height in VIEWPORTS:
        m = got[f"{width}x{height}"]["loaded"]
        check(m["panel"] and m["panel"]["bottom"] <= m["board"]["top"] and not m["after"],
              f"main, {width}px: the control is a row above the lanes: {m['panel']}, lanes from {m['board']['top']}")


def candidate(got: dict, base: dict) -> None:
    check(got["errors"] == [], f"the page raises nothing: {got['errors']}")
    for width, height in VIEWPORTS:
        name, view = f"{width}x{height}", got[f"{width}x{height}"]
        m, main, at = view["loaded"], base[f"{width}x{height}"]["loaded"], view.get("at entry")
        check(m["panel"] is None and m["after"] and m["entry"] and m["entry"]["top"] >= m["strip"]["bottom"] - 0.5,
              f"{name}: closed, only the small entry shows, under the lanes: {m['entry']}, strip to {m['strip']['bottom']}")
        check(m["entry"]["right"] - m["entry"]["left"] <= 160 and m["entry"]["bottom"] - m["entry"]["top"] <= 40.5,
              f"{name}: and it is small: {m['entry']}")
        check(m["board"]["top"] < main["board"]["top"] and m["pause"] and m["pause"]["bottom"] <= m["board"]["top"],
              f"{name}: the lanes moved up by the row it took; the work-pause panel stays above them: "
              f"{main['board']['top']} -> {m['board']['top']}")
        check(at["entry"]["top"] >= 0 and at["entry"]["bottom"] <= at["ih"] + 0.5 and at["docW"] <= at["iw"],
              f"{name}: the entry can be brought into the window, and nothing is wider than it: {at['entry']}")
        if width > 900:
            check(m["docH"] <= m["ih"] and m["entry"]["bottom"] <= m["ih"] + 0.5,
                  f"{name}: with no scrolling at all, the page still held to the window: {m['docH']}")
        opened = view["opened"]
        box = opened["panel"]
        check(box and box["left"] >= 0 and box["top"] >= 0 and box["right"] <= opened["iw"] and box["bottom"] <= opened["ih"]
              and box["right"] - box["left"] <= 380.5 and opened["reachable"] == [True, True],
              f"{name}: Enter opens it, small, whole in the window with nothing over it: {box} {opened['reachable']}")
        check(box["bottom"] <= opened["entry"]["top"] + 0.5, f"{name}: and it does not cover its entry: {box} {opened['entry']}")
        check(view["tabbed"] == "reason", f"{name}: Tab goes into it: {view['tabbed']!r}")
        check(view["escaped"]["panel"] is None and view["escaped"]["focus"] == "entry",
              f"{name}: Escape closes it, and the keyboard is back on the entry: {view['escaped']['focus']!r}")
        check(view["clicked"] and view["clicked away"], f"{name}: a click opens it, and a click elsewhere closes it")
    check(got["unavailable"]["entry"] is None and got["unavailable"]["panel"] is None,
          "a board without the flag shows neither the entry nor the control")


def main() -> int:
    if sys.argv[1:2] == ["--scenario"]:
        print(json.dumps(scenario(Path(sys.argv[2]), Path(sys.argv[3]) if len(sys.argv) > 3 else None)))
        return 0
    with tempfile.TemporaryDirectory(prefix="syrd978-") as tmp:
        archive = subprocess.run(["git", "-C", str(ROOT), "archive", BEFORE, "scripts", "examples", "tests"], check=True,
                                 capture_output=True).stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(tmp, filter="data")
        base = run(Path(tmp))
    before(base)
    candidate(run(ROOT), base)
    print(f"project_completion_place_browser_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
