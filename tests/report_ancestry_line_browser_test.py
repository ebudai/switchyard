#!/usr/bin/env python3
"""SYRD-1177, in a real browser: the board page's "Reports go to" line says exactly what it should.

The board page is rendered from `frontend.render_html` and driven in headless Chromium through `tests/browser_launch`.
Only the two answers the line reads are stubbed: `GET /api/report-ancestry` for the ancestors, and
`GET /api/provider-fallbacks` for the strip beside it, which is left empty. Every other request is refused.

For each answer the whole text of the line is compared, not a fragment of it:
- one healthy parent: its name and prefix, nothing after it;
- two healthy parents: the arrow between them, nothing after either;
- each of the three faults on its own, named after the name in a few words, with the detail in the tooltip:
  `not verified` (reachable, identity not checked), `unreachable`, and `no credential issued`;
- a healthy parent that is also a credential fault, to see that the faults are listed together and comma-separated;
- a chain that stops early, which adds `(stops: ...)` after the last parent.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ticket_board import frontend  # noqa: E402
from tests.browser_launch import launch  # noqa: E402 - Playwright's build, or the installed headless shell

ORIGIN = "http://board.test"
EMPTY_FALLBACKS = {"roles": [], "active": [], "history": []}


def load_playwright() -> Any:
    try:
        from playwright.sync_api import sync_playwright
    except ModuleNotFoundError:
        candidates = sorted((ROOT / ".venv" / "lib").glob("python*/site-packages"))
        if not candidates:
            raise
        sys.path.insert(0, str(candidates[-1]))
        from playwright.sync_api import sync_playwright
    return sync_playwright


def ancestor(name: str, prefix: str, *, verified: bool = True, reachable: bool = True, issued: bool = True,
             problem: str = "", state: str = "") -> dict[str, Any]:
    return {"project": name.lower(), "name": name, "ticket_prefix": prefix, "identity_verified": verified,
            "reachable": reachable, "credential": {"issued": issued, "state": state}, "problem": problem}


HEALTHY = ancestor("Switchyard", "SYRD", state="issued by root at 2026-11-01")

#: (case name, answer from /api/report-ancestry, the exact text the line must show, tooltip texts that must appear)
CASES: list[tuple[str, dict[str, Any], str, list[str]]] = [
    ("one healthy parent", {"ancestors": [HEALTHY]},
     "Switchyard (SYRD)", []),
    ("two healthy parents", {"ancestors": [ancestor("Sapi", "SAPI", state="issued"), HEALTHY]},
     "Sapi (SAPI) \u2192 Switchyard (SYRD)", []),
    ("not verified", {"ancestors": [ancestor("Mefp", "MEFP", verified=False, reachable=True,
                                             problem="identity mismatch", state="issued")]},
     "Mefp (MEFP): not verified", ["identity mismatch"]),
    ("unreachable", {"ancestors": [ancestor("Pgu", "PGU", verified=False, reachable=False,
                                            problem="connection refused", state="issued")]},
     "Pgu (PGU): unreachable", ["connection refused"]),
    ("no credential issued", {"ancestors": [ancestor("Sapi", "SAPI", issued=False, state="none issued")]},
     "Sapi (SAPI): no credential issued", ["none issued"]),
    ("two faults on one parent", {"ancestors": [ancestor("Pgu", "PGU", verified=False, reachable=False,
                                                         issued=False, problem="connection refused")]},
     "Pgu (PGU): unreachable, no credential issued", ["connection refused"]),
    ("healthy then faulty, chain stops", {"ancestors": [HEALTHY,
                                                         ancestor("Mefp", "MEFP", verified=False, issued=False)],
                                          "problem": "its report ancestry is a cycle"},
     "Switchyard (SYRD) \u2192 Mefp (MEFP): not verified, no credential issued (stops: its report ancestry is a cycle)",
     []),
]


def read_line(playwright: Any, answer: dict[str, Any], html: str) -> tuple[str, list[str], list[str]]:
    """The line's text, its ancestors' tooltips, and any page errors, from a browser showing `html`."""
    errors: list[str] = []
    browser = launch(playwright)
    try:
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.on("pageerror", lambda exc: errors.append(str(exc)))

        def handle(route: Any) -> None:
            path = route.request.url[len(ORIGIN):].split("?")[0]
            if path == "/":
                route.fulfill(status=200, content_type="text/html", body=html)
            elif path == "/api/provider-fallbacks":
                route.fulfill(status=200, content_type="application/json", body=json.dumps(EMPTY_FALLBACKS))
            elif path == "/api/report-ancestry":
                route.fulfill(status=200, content_type="application/json", body=json.dumps(answer))
            else:
                route.fulfill(status=404, content_type="application/json", body="{}")

        page.route(ORIGIN + "/**", handle)
        page.goto(ORIGIN + "/")
        page.wait_for_function(
            "() => { const t = document.getElementById('reportAncestry');"
            " return t && !t.textContent.includes('(loading)'); }", timeout=15000)
        text = page.locator("#reportAncestry").evaluate("el => el.textContent")
        titles = page.locator("#reportAncestry .report-ancestor").evaluate_all("els => els.map(e => e.title)")
        return text, titles, errors
    finally:
        browser.close()


def main() -> int:
    html = frontend.render_html(project="syrd", project_name="SYRD", ticket_prefix="SYRD")
    failures: list[str] = []
    sync_playwright = load_playwright()
    with sync_playwright() as playwright:
        for case, answer, expected, tooltip_parts in CASES:
            text, titles, errors = read_line(playwright, answer, html)
            if text != expected:
                failures.append(f"{case}: the line reads {text!r}, expected {expected!r}")
            joined = " | ".join(titles)
            for part in tooltip_parts:
                if part not in joined:
                    failures.append(f"{case}: the tooltip lacks {part!r}: {titles!r}")
            if errors:
                failures.append(f"{case}: page errors: {errors!r}")
    if failures:
        print("report_ancestry_line_browser_test: FAIL", file=sys.stderr)
        for failure in failures:
            print(f"  {failure}", file=sys.stderr)
        return 1
    print(f"report_ancestry_line_browser_test: ok ({len(CASES)} cases)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
