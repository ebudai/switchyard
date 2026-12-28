#!/usr/bin/env python3
"""SYRD-1178, in a real browser: "Project completion..." is in a three-dot menu at the header's top right.

The User: it "should be in a 3-dot menu in the top right". SYRD-978 had put its button in a footer under the lanes; the
footer is gone. The menu and the panel open under the three-dot button.

The real page, served by the real server with the stage-strip suite's board (tall lanes, a strip wider than the window),
in Chromium at desktop and phone widths; only `GET /api/project-completion` is answered here. Main (BEFORE) runs first,
from a git archive, then this tree. What the buttons do is project_completion_test's, against a real board.
"""

from __future__ import annotations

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
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BEFORE = "efce5b1171522a1346e80c4101b15bca014741a3"
PANE_ENV_PREFIXES = ("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL")
#: Desktop widths, either side of where the lanes stop stacking (900px), and a phone.
VIEWPORTS = [(2560, 1440), (1440, 900), (901, 900), (900, 900), (390, 844)]
STATE = {"available": True, "completed": False, "active": 5, "changed_by": "", "changed_at": "", "reason": "", "idle": {}}
CHECKS = 0

#: Boxes in the window, what is open, and where the keyboard is.
MEASURE = """
() => {
  const box = (e) => { if (!e || !e.getClientRects().length) return null;
    const r = e.getBoundingClientRect(); return {left: r.left, right: r.right, top: r.top, bottom: r.bottom}; };
  const button = document.querySelector('.board-menu-button');
  const list = document.getElementById('boardMenuList');
  const entry = document.querySelector('[data-opens="projectCompletionPanel"]');
  const panel = document.getElementById('projectCompletionPanel');
  const hit = (e) => { const r = e.getBoundingClientRect();
    return e.contains(document.elementFromPoint((r.left + r.right) / 2, (r.top + r.bottom) / 2)); };
  const at = document.activeElement;
  return {iw: document.documentElement.clientWidth, ih: innerHeight, docW: document.documentElement.scrollWidth,
          button: box(button), list: box(list), entry: box(entry), panel: box(panel),
          topbar: box(document.querySelector('.topbar')), strip: box(document.getElementById('boardScroll')),
          board: box(document.getElementById('board')), footer: document.querySelector('footer') !== null,
          header: [...document.querySelectorAll('.topbar h1, .topbar label, .topbar .paths div, .stage-nav')]
            .flatMap((e) => { if (e.matches('label, .stage-nav')) return [box(e)];  // Else the text, not the padded box.
              const range = document.createRange(); range.selectNodeContents(e);
              return [...range.getClientRects()].map((r) => ({left: r.left, right: r.right, top: r.top, bottom: r.bottom})); })
            .filter(Boolean),
          hit: Boolean(box(button)) && hit(button),
          reachable: list && list.matches(':popover-open') ? [hit(entry)]
            : panel.matches(':popover-open') ? ['[data-project-reason]', '[data-project-complete]']
              .map((q) => hit(panel.querySelector(q))) : [],
          focus: at === button ? 'button' : at === entry ? 'entry' : at.dataset.projectReason === undefined ? '' : 'reason'};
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
                    got["named"] = page.get_by_role("button", name="Board menu").count()
                    if got["named"]:
                        button = page.get_by_role("button", name="Board menu")
                        for key in ("Enter", "Space"):
                            button.focus()
                            page.keyboard.press(key)
                            got[key] = page.evaluate(MEASURE)
                            page.keyboard.press("Escape")
                            got[f"{key} escaped"] = page.evaluate(MEASURE)
                        page.keyboard.press("Enter")
                        shot(page, f"{width}-menu")
                        page.keyboard.press("Tab")
                        got["tabbed"] = page.evaluate(MEASURE)["focus"]
                        page.keyboard.press("Enter")
                        got["chosen"] = page.evaluate(MEASURE)
                        shot(page, f"{width}-panel")
                        page.keyboard.press("Tab")
                        got["into panel"] = page.evaluate(MEASURE)["focus"]
                        page.keyboard.press("Escape")
                        got["panel escaped"] = page.evaluate(MEASURE)
                        button.click()
                        page.get_by_role("button", name="Project completion").click()
                        got["clicked"] = page.evaluate(MEASURE)
                        page.mouse.click(5, height - 5)
                        got["clicked away"] = page.evaluate(MEASURE)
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
    child = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--scenario", str(root)], preexec_fn=fixture_processes.child_dies_with_this_process(signal.SIGTERM), capture_output=True,
                           text=True, stdin=subprocess.DEVNULL, env={**env, "PYTHONDONTWRITEBYTECODE": "1"}, check=False)
    assert child.returncode == 0, f"the scenario ran in {root}: " + child.stdout[-2000:] + child.stderr[-4000:]
    return json.loads(child.stdout.strip().splitlines()[-1])


def before(got: dict) -> None:
    for width, height in VIEWPORTS:
        m = got[f"{width}x{height}"]["loaded"]
        check(m["footer"] and m["button"] is None, f"main, {width}px: there is a footer under the lanes and no menu")


def on_screen(m: dict, box: dict) -> bool:
    return bool(box) and box["left"] >= 0 and box["top"] >= 0 and box["right"] <= m["iw"] and box["bottom"] <= m["ih"]


def candidate(got: dict, base: dict) -> None:
    check(got["errors"] == [], f"the page raises nothing: {got['errors']}")
    for width, height in VIEWPORTS:
        name, view = f"{width}x{height}", got[f"{width}x{height}"]
        m, main = view["loaded"], base[f"{width}x{height}"]["loaded"]
        button, topbar = m["button"], m["topbar"]
        check(view["named"] == 1, f"{name}: a screen reader is told what the button is: {view['named']}")
        check(button and m["hit"] and m["iw"] - button["right"] <= 20 and 0 <= button["top"] - topbar["top"] <= 20
              and button["bottom"] <= topbar["bottom"], f"{name}: the menu button is at the header's top right: {button} {topbar}")
        covered = [b for b in m["header"] if b["left"] < button["right"] and b["right"] > button["left"]
                   and b["top"] < button["bottom"] and b["bottom"] > button["top"]]
        check(covered == [] and m["docW"] <= m["iw"], f"{name}: it covers nothing, and nothing is wider than the window: {covered}")
        check([m["board"][k] for k in ("left", "right", "top")] == [main["board"][k] for k in ("left", "right", "top")],
              f"{name}: no lane moved: {main['board']} -> {m['board']}")
        check(not m["footer"] and m["list"] is None and m["panel"] is None,
              f"{name}: nothing is left at the bottom, and nothing is open")
        if width > 900:
            check(m["strip"]["bottom"] >= m["ih"] - 0.5, f"{name}: the lanes reach the bottom of the window: {m['strip']}")
        for key in ("Enter", "Space"):
            opened = view[key]
            check(on_screen(opened, opened["list"]) and opened["reachable"] == [True]
                  and opened["list"]["top"] >= opened["button"]["bottom"]
                  and abs(opened["list"]["right"] - opened["button"]["right"]) <= 1,
                  f"{name}: {key} opens the menu under the button, on screen: {opened['list']} {opened['reachable']}")
            closed = view[f"{key} escaped"]
            check(closed["list"] is None and closed["focus"] == "button",
                  f"{name}: Escape closes it and gives the focus back: {closed['focus']!r}")
        check(view["tabbed"] == "entry", f"{name}: Tab goes into the menu: {view['tabbed']!r}")
        for way in ("chosen", "clicked"):
            shown = view[way]
            box = shown["panel"]
            check(shown["list"] is None and on_screen(shown, box) and box["top"] >= shown["button"]["bottom"]
                  and box["top"] - shown["button"]["bottom"] <= 8 and box["right"] - box["left"] <= 380.5
                  and abs(box["right"] - shown["button"]["right"]) <= 1 and shown["reachable"] == [True, True],
                  f"{name}, {way}: the panel replaces the menu, under the button, on screen: {box} {shown['reachable']}")
        check(view["into panel"] == "reason", f"{name}: Tab goes into the panel: {view['into panel']!r}")
        check(view["panel escaped"]["panel"] is None and view["panel escaped"]["focus"] == "button",
              f"{name}: Escape closes the panel and gives the focus back: {view['panel escaped']['focus']!r}")
        check(view["clicked away"]["panel"] is None, f"{name}: a click elsewhere closes it")
    hidden = got["unavailable"]
    check(hidden["button"] is None and hidden["entry"] is None and hidden["panel"] is None,
          "a board without the flag shows no menu button, entry or panel")


def main() -> int:
    if sys.argv[1:2] == ["--scenario"]:
        print(json.dumps(scenario(Path(sys.argv[2]), Path(sys.argv[3]) if len(sys.argv) > 3 else None)))
        return 0
    with tempfile.TemporaryDirectory(prefix="syrd1178-") as tmp:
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
