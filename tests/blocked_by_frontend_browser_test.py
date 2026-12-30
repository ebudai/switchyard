#!/usr/bin/env python3
"""Regression test: Add Blocker persists from the real browser detail UI, as a confirmed set_blockers (SYRD-598)."""

from __future__ import annotations

import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ticket_board.app import ASSIGNEES, STATES, iso_now
from scripts.ticket_board.frontend import HTML
from scripts.ticket_board.server import DirectorNotifier, TicketBoardServer
from tests.browser_launch import launch  # noqa: E402 - Playwright's build, or the installed headless shell
from tests.board_ui_stub import HeldAnswers, blockers_op, stub_board_ui


# A load already in flight may have been fetched before the change just made to the fake: let it finish, then load.
FRESH_LOAD = """async () => {
  while (state.loadInFlight) await state.loadInFlight;
  await requestBoardReload();
}"""


# The board's answer to a confirmed action comes this long after the confirmation (SYRD-1294): wait for it.
ANSWER_HOLD_SECONDS = 0.7


def held(ticket: dict[str, Any]) -> dict[str, Any]:
    time.sleep(ANSWER_HOLD_SECONDS)
    return ticket


def load_playwright() -> object:
    try:
        from playwright.sync_api import sync_playwright
    except ModuleNotFoundError:
        candidates = sorted((ROOT / ".venv" / "lib").glob("python*/site-packages"))
        candidates.extend(sorted(Path("/tmp/pgu-playwright-venv/lib").glob("python*/site-packages")))
        if not candidates:
            raise
        sys.path.insert(0, str(candidates[-1]))
        from playwright.sync_api import sync_playwright
    return sync_playwright


class QuietNotifier(DirectorNotifier):
    def __init__(self) -> None:
        super().__init__(sender=lambda payload: None, batch_window_seconds=0.01)


class BlockerBoardApp:
    store_backend = "postgres"

    def __init__(self, frames: Path, assets: Path) -> None:
        self.frame_dir = frames.resolve()
        self.asset_dir = assets.resolve()
        self.update_calls: list[tuple[str, dict[str, Any], str | None]] = []
        self.tickets: list[dict[str, Any]] = [
            self.ticket("PGU-503", "Target ticket", state="analysis", assignee="ops"),
            self.ticket("PGU-502", "Source blocker", state="analysis", assignee="app"),
            self.ticket("PGU-501", "Second blocker", state="analysis", assignee="main"),
            self.ticket("PGU-504", "Newest candidate", state="done", assignee="main"),
        ]

    def ticket(self, ticket_id: str, title: str, *, state: str, assignee: str) -> dict[str, Any]:
        return {
            "id": ticket_id,
            "title": title,
            "body": f"Body for {ticket_id}",
            "assignee": assignee,
            "state": state,
            "blocked_by": [],
            "blockers": [],
            "blocked_reason": "",
            "implementation": "",
            "audit_prompt": "",
            "audit_signoff": False,
            "needs_inspection": False,
            "inspector_signoff": False,
            "needs_user_signoff": False,
            "user_signoff": False,
            "manually_controlled": False,
            "parked": False,
            "commit_hash": "",
            "commit_exempt": False,
            "parent_id": "",
            "created": "2026-07-17T00:00:00+00:00",
            "updated": "2026-07-17T00:00:00+00:00",
            "comments": [],
            "screenshots": [],
            "screenshots_info": [],
            "screenshot": None,
            "screenshot_available": False,
        }

    def store_signature(self) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
        return tuple((str(ticket["id"]), str(ticket["updated"]), tuple(ticket["blocked_by"])) for ticket in self.tickets)

    def snapshot(self) -> dict[str, object]:
        return {
            "tickets": self.tickets,
            "errors": [],
            "states": list(STATES),
            "assignees": list(ASSIGNEES),
            "screenshots": [],
            "store_backend": self.store_backend,
            "store_path": "postgres",
            "frame_dir": str(self.frame_dir),
            "asset_dir": str(self.asset_dir),
            "refreshed_at": iso_now(),
        }

    def update_ticket(self, ticket_id: str, patch: dict[str, Any], *, caller_role: str | None = None) -> dict[str, Any]:
        self.update_calls.append((ticket_id, patch, caller_role))
        assert ticket_id == "PGU-503", ticket_id
        assert caller_role == "user", caller_role  # SYRD-598: the User, confirming a Director operation
        ticket = next(item for item in self.tickets if item["id"] == ticket_id)
        if len(self.update_calls) == 1:
            assert patch == {"blocked_by": ["PGU-502"], "blocked_reason": "Waiting on PGU-502."}, patch
            ticket["blocked_by"] = list(patch["blocked_by"])
            ticket["blockers"] = [{"id": "PGU-502", "resolved": False}]
            ticket["blocked_reason"] = patch["blocked_reason"]
        elif len(self.update_calls) == 2:
            assert patch == {"blocked_by": ["PGU-502", "PGU-501"], "blocked_reason": "Waiting on PGU-502."}, patch
            ticket["blocked_by"] = list(patch["blocked_by"])
            ticket["blockers"] = [{"id": "PGU-502", "resolved": False}, {"id": "PGU-501", "resolved": False}]
            ticket["blocked_reason"] = patch["blocked_reason"]
        else:
            assert patch == {"blocked_by": ["PGU-501"], "blocked_reason": "Waiting on PGU-502."}, patch
            ticket["blocked_by"] = list(patch["blocked_by"])
            ticket["blockers"] = [{"id": "PGU-501", "resolved": False}]
            ticket["blocked_reason"] = patch["blocked_reason"]
        ticket["updated"] = iso_now()
        return ticket


class RecordingBoardApp(BlockerBoardApp):
    """The fake board for the held answers (SYRD-1294): it takes any blocker change, and keeps every one it takes."""

    def update_ticket(self, ticket_id: str, patch: dict[str, Any], *, caller_role: str | None = None) -> dict[str, Any]:
        self.update_calls.append((ticket_id, patch, caller_role))
        ticket = next(item for item in self.tickets if item["id"] == ticket_id)
        ticket["blocked_by"] = list(patch["blocked_by"])
        ticket["blockers"] = [{"id": blocker, "resolved": False} for blocker in patch["blocked_by"]]
        ticket["blocked_reason"] = patch["blocked_reason"]
        ticket["updated"] = iso_now()
        return ticket


def run_held_answers(playwright: object, server_port: int, app: RecordingBoardApp) -> None:
    """SYRD-1294: what a person types while the board answers stays in the field, and the reason is not written over."""
    browser = launch(playwright)
    try:
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        gate = HeldAnswers()
        stub_board_ui(page, lambda: app.tickets, lambda ticket: [blockers_op(ticket)],
                      perform=lambda ticket_id, _op, payload: app.update_ticket(ticket_id, payload, caller_role="user"),
                      gate=gate)
        page.goto(f"http://127.0.0.1:{server_port}/", wait_until="domcontentloaded")
        page.locator(".column-title", has_text="Triage").wait_for(timeout=5000)
        page.locator(".card", has=page.locator(".card-id", has_text="PGU-503")).click()
        page.locator(".detail-modal").wait_for(timeout=5000)
        picker = page.locator(
            ".detail-modal select", has=page.locator("option", has_text="Choose a non-terminal ticket"))
        add_blocker = page.locator(".detail-modal").get_by_role("button", name="Add Blocker")
        reason = page.get_by_role("textbox", name="Why this ticket is blocked")

        def add_held(choice: str, expected: str) -> None:
            gate.holding = True
            picker.select_option(choice)
            add_blocker.click()
            dialog = page.locator("[data-board-ui-dialog='set_blockers']")
            dialog.locator("[data-board-ui-summary]").wait_for(timeout=5000)
            assert expected in dialog.locator("[data-board-ui-summary]").inner_text(), expected
            dialog.locator("[data-board-ui-confirm]").click()
            for _ in range(100):  # the board has the action when its answer is held
                if gate.pending:
                    break
                page.wait_for_timeout(50)
            assert len(gate.pending) == 1, "the action never reached the board"

        def answer_arrives(blocker: str) -> None:
            gate.holding = False
            gate.release()
            page.wait_for_function(
                "(blocker) => document.querySelector('.detail-modal')?.textContent"
                ".includes('Remove Blocker ' + blocker)",
                arg=blocker, timeout=5000,
            )
            page.wait_for_function("() => !state.loadInFlight", timeout=5000)

        # The field was empty: what is typed while the board answers is kept, and the reason sent is not put there.
        add_held("PGU-502", "Blocked reason: Waiting on PGU-502.")
        reason.fill("Needs the new driver first")
        old = picker.element_handle()
        page.evaluate(FRESH_LOAD)  # the page is drawn again while the answer is still on its way
        page.wait_for_function("(node) => !node.isConnected", arg=old, timeout=5000)
        answer_arrives("PGU-502")
        typed = reason.input_value()
        assert typed == "Needs the new driver first", f"the answer wrote over it: {typed!r}"
        assert app.tickets[0]["blocked_reason"] == "Waiting on PGU-502.", app.tickets[0]["blocked_reason"]

        # The field had a reason: what is typed after the press is kept; the board has the reason that was pressed with.
        reason.fill("Typed before")
        add_held("PGU-501", "Blocked reason: Typed before")
        old = picker.element_handle()
        page.evaluate(FRESH_LOAD)  # SYRD-1311: drawn again while the answer is held; the removed field still holds the press
        page.wait_for_function("(node) => !node.isConnected", arg=old, timeout=5000)
        reason.fill("Typed after the redraw")  # the field shown now, which differs from what was pressed with
        answer_arrives("PGU-501")
        assert reason.input_value() == "Typed after the redraw", f"the answer wrote over it: {reason.input_value()!r}"
        assert app.tickets[0]["blocked_reason"] == "Typed before", app.tickets[0]["blocked_reason"]
        assert page_errors == [], page_errors
    finally:
        browser.close()


def run_browser_check(playwright: object, server_port: int, app: BlockerBoardApp) -> None:
    browser = launch(playwright)
    try:
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))

        seen = stub_board_ui(
            page, lambda: app.tickets, lambda ticket: [blockers_op(ticket)],
            perform=lambda ticket_id, _op, payload: held(app.update_ticket(ticket_id, payload, caller_role="user")),
        )

        def confirm(expected: str) -> None:
            dialog = page.locator("[data-board-ui-dialog='set_blockers']")
            dialog.locator("[data-board-ui-summary]").wait_for(timeout=5000)
            text = dialog.locator("[data-board-ui-summary]").inner_text()
            assert expected in text, text
            dialog.locator("[data-board-ui-confirm]").click()

        page.goto(f"http://127.0.0.1:{server_port}/", wait_until="domcontentloaded")
        page.locator(".column-title", has_text="Triage").wait_for(timeout=5000)
        page.locator(".card", has=page.locator(".card-id", has_text="PGU-503")).click()
        page.locator(".detail-modal").wait_for(timeout=5000)

        blocker_picker = page.locator(
            ".detail-modal select", has=page.locator("option", has_text="Choose a non-terminal ticket"))
        add_blocker = page.locator(".detail-modal").get_by_role("button", name="Add Blocker")
        notice = page.locator(".detail-modal [data-blocker-notice]")

        def redraw() -> None:
            # What any board change does to an open ticket page: it is drawn again from nothing.
            old = blocker_picker.element_handle()
            page.evaluate(FRESH_LOAD)
            page.wait_for_function("(node) => !node.isConnected", arg=old, timeout=5000)

        # SYRD-1294: a cancelled add writes no reason, so the add that follows names the ticket it is for.
        blocker_picker.select_option("PGU-501")
        add_blocker.click()
        dialog = page.locator("[data-board-ui-dialog='set_blockers']")
        dialog.locator("[data-board-ui-summary]").wait_for(timeout=5000)
        dialog.locator("[data-board-ui-cancel]").click()
        reason = page.get_by_role("textbox", name="Why this ticket is blocked")
        assert reason.input_value() == "", f"a cancelled add wrote a reason: {reason.input_value()!r}"
        assert app.update_calls == [], app.update_calls
        blocker_picker.select_option("PGU-502")

        # SYRD-1293: choose, redraw, press: the confirmation names the chosen ticket.
        blocker_picker.select_option("PGU-502")
        redraw()
        assert blocker_picker.input_value() == "PGU-502", f"the redraw lost the choice: {blocker_picker.input_value()!r}"
        add_blocker.click()
        confirm("Blocked reason: Waiting on PGU-502.")

        page.wait_for_function(
            "() => document.querySelector('.detail-modal')?.textContent.includes('Waiting on PGU-502.')",
            timeout=5000,
        )
        assert page_errors == []
        assert len(app.update_calls) == 1
        assert app.tickets[0]["blocked_by"] == ["PGU-502"]
        assert app.tickets[0]["blocked_reason"] == "Waiting on PGU-502."
        page.wait_for_function(
            "() => document.querySelector('.detail-modal')?.textContent.includes('PGU-502')",
            timeout=5000,
        )

        # The choice is used once the board's answer is back: wait for the empty picker, do not read it before.
        page.wait_for_function(
            "() => document.querySelector('.detail-modal select[data-draft-key=blockerChoice]')?.value === ''",
            timeout=5000,
        )
        page.wait_for_function("() => !state.loadInFlight", timeout=5000)
        assert blocker_picker.input_value() == "", blocker_picker.input_value()
        redraw()
        assert blocker_picker.input_value() == "", blocker_picker.input_value()

        # SYRD-1293: pressing with nothing chosen says so, on the ticket page, and still says so after a redraw.
        assert not notice.is_visible()
        add_blocker.click()
        assert notice.is_visible(), "Add Blocker with nothing chosen said nothing"
        assert notice.inner_text() == "Choose a ticket to add as a blocker first.", notice.inner_text()
        redraw()
        assert notice.is_visible(), "the redraw took the notice away"
        page.wait_for_timeout(300)
        assert page.locator("[data-board-ui-dialog]").count() == 0 and len(app.update_calls) == 1, app.update_calls
        blocker_picker.select_option("PGU-501")
        assert not notice.is_visible(), "a choice was made and the notice stayed"
        redraw()
        assert not notice.is_visible(), "the redraw brought the notice back"
        blocker_picker.select_option("")

        # A choice that can no longer be chosen gives way to the placeholder, and stays gone.
        blocker_picker.select_option("PGU-501")
        second = next(item for item in app.tickets if item["id"] == "PGU-501")
        second["state"] = "done"
        redraw()
        shown = blocker_picker.evaluate("(select) => [select.selectedIndex, select.value]")
        assert shown == [0, ""], f"a finished ticket is no longer a choice: {shown}"
        second["state"] = "analysis"
        redraw()
        assert blocker_picker.input_value() == "", blocker_picker.input_value()

        # Another ticket opened meanwhile starts with an empty choice, and with nothing said to it.
        blocker_picker.select_option("PGU-501")
        redraw()
        assert blocker_picker.input_value() == "PGU-501", blocker_picker.input_value()
        page.locator(".detail-modal button.ticket-ref", has_text="PGU-502").first.click()
        page.wait_for_function("() => state.selectedId === 'PGU-502'", timeout=5000)
        assert blocker_picker.input_value() == "", f"another ticket took the choice: {blocker_picker.input_value()!r}"
        add_blocker.click()
        assert notice.is_visible()
        page.evaluate("openDetail('PGU-503')")
        assert blocker_picker.input_value() == "", blocker_picker.input_value()
        assert not notice.is_visible(), "another ticket's notice followed"
        add_blocker.click()
        assert notice.is_visible()
        page.evaluate("openDetail('PGU-502')")
        page.evaluate("openDetail('PGU-503')")
        assert not notice.is_visible(), "a notice from an earlier visit came back"

        # A confirmation the person cancels keeps their choice for another try.
        blocker_picker.select_option("PGU-501")
        add_blocker.click()
        page.locator("[data-board-ui-dialog='set_blockers'] [data-board-ui-cancel]").click()
        redraw()
        assert blocker_picker.input_value() == "PGU-501", f"cancelling lost the choice: {blocker_picker.input_value()!r}"
        add_blocker.click()
        confirm("Blocked by: PGU-502, PGU-501")
        page.wait_for_function(
            "() => document.querySelector('.detail-modal')?.textContent.includes('Remove Blocker PGU-501')",
            timeout=5000,
        )
        assert page_errors == []
        assert len(app.update_calls) == 2
        assert app.tickets[0]["blocked_by"] == ["PGU-502", "PGU-501"]
        assert app.tickets[0]["blocked_reason"] == "Waiting on PGU-502."

        page.get_by_role("textbox", name="Why this ticket is blocked").fill("")
        page.locator(".detail-modal").get_by_role("button", name="Remove Blocker PGU-502").click()
        confirm("Blocked reason: Waiting on PGU-502.")
        page.wait_for_function(
            "() => !document.querySelector('.detail-modal')?.textContent.includes('Remove Blocker PGU-502')"
            " && document.querySelector('.detail-modal')?.textContent.includes('Remove Blocker PGU-501')",
            timeout=5000,
        )
        assert page_errors == []
        assert len(app.update_calls) == 3
        assert app.tickets[0]["blocked_by"] == ["PGU-501"]
        assert app.tickets[0]["blocked_reason"] == "Waiting on PGU-502."
        assert [(s["action"], s["caller"]) for s in seen if "action" in s] == [("set_blockers", "user")] * 3
    finally:
        browser.close()


@contextmanager
def serving(app: BlockerBoardApp) -> Iterator[int]:
    server = TicketBoardServer(("127.0.0.1", 0), app, director_notifier=QuietNotifier())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def main() -> int:
    assert "persistDetailDraftField(" not in HTML
    # Removing a blocker keeps the reason while anything is still awaited, and clears it with the last one:
    # the board refuses a reason with nothing to wait on (SYRD-285).
    assert "const remainingReason = nextBlockedBy.length === 0 ? '' : (ticket.blocked_reason || '');" in HTML
    assert "await runBoardUiOperation(ticket, 'set_blockers', { blocked_by: nextBlockedBy, blocked_reason: blockedReasonValue });" in HTML
    sync_playwright = load_playwright()
    with tempfile.TemporaryDirectory(prefix="blocked-by-browser.") as tmpdir:
        root = Path(tmpdir)
        frames = root / "frames"
        assets = root / "assets"
        frames.mkdir()
        assets.mkdir()

        app = BlockerBoardApp(frames, assets)
        with serving(app) as port, sync_playwright() as playwright:
            run_browser_check(playwright, port, app)
        held = RecordingBoardApp(frames, assets)
        with serving(held) as port, sync_playwright() as playwright:
            run_held_answers(playwright, port, held)

    print("blocked_by_frontend_browser_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
