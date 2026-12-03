#!/usr/bin/env python3
"""Regression test: on a legacy board the User's Send to Director uses the User's reopen action, not route.

SYRD-629 replaced the comment box's Return for Rework button with the UAT panel's
Send to Director, which takes a short message and says where the ticket goes.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ticket_board.frontend import HTML
from tests.ticket_board_ui_harness import BoardHarness, load_playwright, ticket_payload, wait_for_ticket_field


def run_browser_check(playwright: Any, harness: BoardHarness) -> None:
    launch: dict = {"headless": True}
    if Path("/opt/google/chrome/chrome").is_file():
        launch["executable_path"] = "/opt/google/chrome/chrome"
    browser = playwright.chromium.launch(**launch)
    try:
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))

        page.goto(harness.url, wait_until="domcontentloaded")
        page.locator(".column-title", has_text="UAT").wait_for(timeout=5000)
        page.locator(".card", has=page.locator(".card-id", has_text="PGU-512")).click()
        modal = page.locator(".detail-modal")
        modal.wait_for(timeout=5000)

        # SYRD-598: the board page acts as the User; there is no author to pick.
        assert modal.locator("[data-comment-author='user']").count() == 1
        assert modal.get_by_placeholder("Add a comment or bounce-back note").input_value() == ""
        assert modal.get_by_role("button", name="Return for Rework").count() == 0
        panel = modal.locator("[data-uat-panel='PGU-512']")
        panel.locator("[data-uat-message]").fill("The schedule shows last week.")
        panel.locator("[data-uat-decision='send']").click()
        dialog = page.locator("[data-board-ui-dialog='user_reopen']")
        dialog.wait_for(timeout=5000)
        assert "Send this ticket and your message to the Director?" in dialog.text_content()
        assert "back to the Director" in dialog.locator("[data-board-ui-next]").text_content()
        dialog.locator("[data-board-ui-confirm]").click()

        wait_for_ticket_field(page, harness.url, "PGU-512", "ticket.state === 'analysis'")
        page.locator(".column-title", has_text="Triage").wait_for(timeout=5000)
        assert page_errors == []
        # One reopen, by the User, carrying the User's message to the Director.
        assert harness.app.action_log == [("PGU-512", "user", {
            "state": "analysis", "comment": {"who": "user", "text": "The schedule shows last week."}})], harness.app.action_log
    finally:
        browser.close()


def main() -> int:
    assert "await updateTicketAction(ticketId, 'user_reopen', { reason: actionReason(patch) }, normalizedCaller);" in HTML
    assert "nextState === 'analysis' &&\n          patch.comment &&" not in HTML
    sync_playwright = load_playwright()
    tickets = [
        ticket_payload(
            "PGU-512",
            "Return for Rework",
            state="user_review",
            assignee="director",
            needs_user_signoff=True,
        )
    ]
    import tempfile

    from tests.board_ui_user_record import trust_board_ui_users

    with tempfile.TemporaryDirectory(prefix="syrd976-reopen.") as registry:
        # SYRD-976: the User's reopen is the User's own decision, taken only from the User's own connection: the page
        # is the approved desktop account's, as the UAT browser suites' is.
        trust_board_ui_users(Path(registry), [{"account": "board-ui-user", "uid": 4242424}], peer_uid=4242424)
        with BoardHarness(tickets) as harness:
            with sync_playwright() as playwright:
                run_browser_check(playwright, harness)
    print("user_reopen_return_rework_browser_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
