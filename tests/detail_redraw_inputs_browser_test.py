#!/usr/bin/env python3
"""SYRD-1293: what a person has put into an open ticket page survives the page being drawn again.

The page redraws an open ticket whenever anything on the board changes. Every input it offers for filling in
before a button is pressed keeps its value through that; another ticket starts with its own values; and the
inputs whose own button succeeded go back to what the board says. The blocker picker's button is covered by
blocked_by_frontend_browser_test.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.browser_launch import launch  # noqa: E402 - Playwright's build, or the installed headless shell
from tests.ticket_board_ui_harness import (  # noqa: E402
    BoardHarness,
    create_clipboard_png_payload,
    load_playwright,
    ticket_payload,
)

# Every input of the page that is filled in before something is pressed. The toggles in the tag row act as soon
# as they are clicked, the file chooser is not typed into, and a read-only field is not filled by anyone.
INPUTS = """() => Array.from(document.querySelectorAll(
    '#detailContent input, #detailContent select, #detailContent textarea'))
  .filter((el) => el.type !== 'file' && !el.readOnly && !el.closest('.tag-row'))
  .map((el) => [
    el.dataset.draftKey || el.getAttribute('aria-label') || el.placeholder || el.closest('label')?.textContent.trim()
      || el.tagName,
    el.type === 'checkbox' ? el.checked : el.value,
  ])"""

# Put something other than what is there into each of them, without pressing anything.
FILL = """() => Array.from(document.querySelectorAll(
    '#detailContent input, #detailContent select, #detailContent textarea'))
  .filter((el) => el.type !== 'file' && !el.readOnly && !el.closest('.tag-row'))
  .forEach((el, index) => {
    if (el.type === 'checkbox') el.checked = !el.checked;
    else if (el.tagName === 'SELECT') el.value = Array.from(el.options).map((o) => o.value).filter((v) => v !== el.value).pop();
    else if (el.type === 'number') el.value = '7';
    else el.value = `typed ${index}`;
  })"""

# The line the page shows at the moment the answer to the save is taken: a load after it would draw the same answer
# again from the state, so a check read later would prove nothing about the line that the answer was written to.
ANSWER_ON_LINE = """async () => {
  for (let i = 0; i < 500; i++) {
    if (state.complexityAnswer && state.complexityAnswer.text.includes('refused by the test')) {
      return document.querySelector('#detailContent [data-complexity-panel] > .meta')?.textContent ?? null;
    }
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
  return 'no answer';
}"""

# A load already in flight may have been fetched before the change just made to the fake: let it finish, then load.
FRESH_LOAD = """async () => {
  while (state.loadInFlight) await state.loadInFlight;
  await requestBoardReload();
}"""

# Every scroll position on the page, the window's and each element's, back at the top.
SCROLL_TOP = """() => {
  window.scrollTo(0, 0);
  document.querySelectorAll('*').forEach((el) => { if (el.scrollTop) el.scrollTop = 0; });
}"""
SCROLLED = """() => window.scrollY > 0 || Array.from(document.querySelectorAll('*')).some((el) => el.scrollTop > 0)"""
# Whether a reader can see any of the element: not scrolled out of its scroll container, nor out of the window.
IN_VIEW = """(el) => {
  const r = el.getBoundingClientRect();
  for (let p = el.parentElement; p; p = p.parentElement) {
    const overflow = getComputedStyle(p).overflowY;
    if ((overflow === 'auto' || overflow === 'scroll') && p.scrollHeight > p.clientHeight) {
      const c = p.getBoundingClientRect();
      if (r.bottom <= c.top || r.top >= c.bottom) return false;
    }
  }
  return r.bottom > 0 && r.top < window.innerHeight;
}"""

EXPECTED = {
    "uatMessage", "title", "mergeTarget", "complexityLevel", "complexityReason", "complexityFable", "parentId",
    "blockedReason", "blockerChoice", "implementation", "auditPrompt", "attachSet", "attachAttempt", "attachLabel",
    "commentText", "commentUrgent",
}
ATTACH = ("attachSet", "attachAttempt", "attachLabel")
# The board's answer to a save comes this long after it, unless the check holds it (SYRD-1294).
ANSWER_HOLD_SECONDS = 0.7
CHOSEN = {"attachSet": "attempt", "attachAttempt": "3", "attachLabel": "zoom"}
BLANK = {"attachSet": "", "attachAttempt": "", "attachLabel": ""}


def run_browser_check(playwright: object) -> None:
    with BoardHarness([]) as harness:
        first = ticket_payload("PGU-601", "Waiting for the User", state="user_review", assignee="ops",
                               needs_user_signoff=True)
        first["complexity"] = {"level": 1, "reason": "one line", "allow_fable": False}
        harness.app.tickets["PGU-601"] = first
        harness.app.tickets["PGU-602"] = ticket_payload("PGU-602", "Another ticket", state="in_progress", assignee="app")
        harness.app._refresh_blockers()
        picture = harness.make_png("shot.png")

        browser = launch(playwright)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page_errors: list[str] = []
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            refuse = {"complexity": False, "upload": False}
            hold_saves = {"on": False}
            held_saves: list[Callable[[], None]] = []

            def set_complexity(route: Any) -> None:
                refused = refuse["complexity"]

                def answer() -> None:
                    if refused:
                        route.fulfill(status=400, content_type="text/plain", body="refused by the test")
                        return
                    sent = route.request.post_data_json
                    ticket = harness.app.tickets["PGU-601"]
                    # The board stores the reason trimmed, so what it says is what the page has to show.
                    ticket["complexity"] = {"level": sent["complexity"], "reason": sent["reason"].strip(),
                                            "allow_fable": sent["allow_fable"]}
                    harness.app._touch(ticket)
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({"ticket": ticket}))

                if hold_saves["on"]:
                    held_saves.append(answer)  # given when the check releases it
                    return
                time.sleep(ANSWER_HOLD_SECONDS)
                answer()

            def release_saves() -> None:
                while held_saves:
                    held_saves.pop(0)()

            def upload(route: Any) -> None:
                if refuse["upload"]:
                    route.fulfill(status=500, content_type="text/plain", body="refused by the test")
                else:
                    route.continue_()

            page.route("**/actions/set_complexity", set_complexity)
            page.route("**/api/upload*", upload)

            def values() -> dict[str, Any]:
                pairs = page.evaluate(INPUTS)
                assert len(dict(pairs)) == len(pairs), pairs
                return dict(pairs)

            def open_ticket(ticket_id: str) -> dict[str, Any]:
                page.evaluate("(id) => openDetail(id)", ticket_id)
                return values()

            def redraw() -> None:
                old = page.locator("#detailContent .detail-box").element_handle()
                page.evaluate(FRESH_LOAD)
                page.wait_for_function("(node) => !node.isConnected", arg=old, timeout=5000)

            def settles(expression: str, what: str) -> None:
                try:
                    page.wait_for_function(expression, timeout=5000)
                except Exception as exc:  # noqa: BLE001 - a wait that runs out is this check failing
                    raise AssertionError(f"{what}: {values()}") from exc

            page.goto(harness.url, wait_until="domcontentloaded")
            page.locator(".card", has=page.locator(".card-id", has_text="PGU-601")).click()
            page.locator(".detail-modal").wait_for(timeout=5000)

            other = open_ticket("PGU-602")
            untouched = open_ticket("PGU-601")
            page.evaluate(FILL)
            typed = values()
            unchanged = [name for name in typed if typed[name] == untouched[name]]
            assert unchanged == [], f"these were not given a new value, so keeping them would prove nothing: {unchanged}"
            redraw()
            kept = values()
            lost = [name for name in typed if kept.get(name) != typed[name]]
            assert lost == [], f"lost by a redraw: {lost}"
            assert set(kept) == EXPECTED, sorted(set(kept) ^ EXPECTED)

            # Another ticket starts with its own values, and the first one's are gone once it was left.
            assert open_ticket("PGU-602") == other, values()
            assert open_ticket("PGU-601") == untouched, values()

            # SYRD-1294: a redraw puts the field that was last used back without scrolling the page to it: the reader
            # may have scrolled up to read the ticket.
            comment = page.locator("#detailContent [data-draft-key='commentText']")
            comment.focus()
            page.evaluate(SCROLL_TOP)
            assert not comment.evaluate(IN_VIEW), "the comment box was in view, so the check would prove nothing"
            redraw()
            assert not page.evaluate(SCROLLED), "a redraw scrolled the page to the field it put back"
            assert not comment.evaluate(IN_VIEW), "a redraw scrolled the page to the field it put back"

            # Complexity: a refused save keeps what was set; a saved one shows what the board now says, and follows it.
            def choose_complexity() -> None:
                page.locator("#detailContent [data-draft-key='complexityLevel']").select_option("2")
                page.locator("#detailContent [data-draft-key='complexityReason']").fill("  two modules  ")
                page.locator("#detailContent [data-draft-key='complexityFable']").check()

            def complexity() -> tuple[Any, Any, Any]:
                now = values()
                return now["complexityLevel"], now["complexityReason"], now["complexityFable"]

            save = page.locator("#detailContent").get_by_role("button", name="Save Complexity")
            answer = page.locator("#detailContent [data-complexity-panel] > .meta")
            line_text = "() => document.querySelector('#detailContent [data-complexity-panel] > .meta')?.textContent"
            reason_field = page.locator("#detailContent [data-draft-key='complexityReason']")
            level_field = page.locator("#detailContent [data-draft-key='complexityLevel']")
            fable_field = page.locator("#detailContent [data-draft-key='complexityFable']")
            saved = (f"{line_text} === 'Saved.' && document.querySelector('[data-complexity-summary]')"
                     "?.textContent.includes('two modules') && !state.loadInFlight")

            choose_complexity()
            # SYRD-1294: a refusal answered after the page was drawn again lands on the line the page shows now.
            refuse["complexity"] = True
            hold_saves["on"] = True
            save.click()
            settles(f"{line_text} === 'Saving...'", "the save never said it was saving")
            redraw()
            assert answer.inner_text() == "Saving...", f"a redraw took the saving line: {answer.inner_text()!r}"
            release_saves()
            hold_saves["on"] = False
            shown = page.evaluate(ANSWER_ON_LINE)
            assert shown == "refused by the test", f"the refusal did not reach the line: {shown!r}"
            redraw()
            assert complexity() == ("2", "  two modules  ", True), f"a refused save lost what was set: {complexity()}"
            refuse["complexity"] = False

            def saved_once_more() -> None:
                save.click()
                settles(saved, "the save never answered 'Saved.'")
                page.evaluate("() => document.activeElement?.blur()")

            saved_once_more()
            assert complexity() == ("2", "two modules", True), f"what was typed stayed over what was saved: {complexity()}"
            # SYRD-1294: the answer stays on its line through a redraw, and a change to any of the three clears it.
            assert answer.inner_text() == "Saved.", f"the answer did not stay: {answer.inner_text()!r}"
            redraw()
            assert answer.inner_text() == "Saved.", f"a redraw emptied the answer: {answer.inner_text()!r}"
            reason_field.fill("two modules!")
            assert answer.inner_text() == "", "a change to the reason left the answer on its line"
            reason_field.fill("two modules")
            page.evaluate("() => document.activeElement?.blur()")
            saved_once_more()
            level_field.select_option("3")
            assert answer.inner_text() == "", "a change to the level left the answer on its line"
            saved_once_more()
            fable_field.uncheck()
            assert answer.inner_text() == "", "a change to Allow Fable left the answer on its line"
            saved_once_more()
            # Leaving the ticket takes the answer away: another visit starts with none.
            open_ticket("PGU-602")
            open_ticket("PGU-601")
            assert answer.inner_text() == "", f"leaving the ticket kept the answer: {answer.inner_text()!r}"

            harness.app.tickets["PGU-601"]["complexity"] = {"level": 3, "reason": "raised", "allow_fable": False}
            harness.app._touch(harness.app.tickets["PGU-601"])
            redraw()
            assert complexity() == ("3", "raised", False), f"a saved value was restored as a draft: {complexity()}"

            # SYRD-1294: Merge Into with no target says what is missing, under the field; a redraw keeps that, and a
            # typed target takes it away. Nothing is offered until there is a target.
            target = page.locator("#detailContent input[aria-label='Merge target ticket']")
            merge_notice = page.locator("#detailContent [data-merge-notice]")
            target.fill("")
            page.get_by_role("button", name="Merge Into…").click()
            assert merge_notice.is_visible(), "Merge Into with no target said nothing"
            assert merge_notice.inner_text() == "Type the ticket to merge into first.", merge_notice.inner_text()
            redraw()
            assert merge_notice.is_visible(), "the redraw took the merge notice away"
            assert page.locator("[data-board-ui-dialog]").count() == 0, "a merge with no target was offered"
            target.fill("PGU-602")
            assert not merge_notice.is_visible(), "a typed target left the notice up"
            target.fill("")
            # Leaving the ticket takes the notice away too.
            page.get_by_role("button", name="Merge Into…").click()
            assert merge_notice.is_visible(), "Merge Into with no target said nothing"
            open_ticket("PGU-602")
            open_ticket("PGU-601")
            assert not merge_notice.is_visible(), "leaving the ticket kept the merge notice"

            # Attaching: the set options go with the picture, stay when it fails, and are empty once it is attached.
            def choose_attach() -> None:
                page.locator("#detailContent [data-attach-set]").select_option(CHOSEN["attachSet"])
                page.locator("#detailContent [data-attach-attempt]").fill(CHOSEN["attachAttempt"])
                page.locator("#detailContent [data-attach-label]").fill(CHOSEN["attachLabel"])

            def attach_options() -> dict[str, Any]:
                now = values()
                return {name: now[name] for name in ATTACH}

            def shots() -> list[str]:
                return [Path(path).name for path in harness.ticket("PGU-601")["screenshots"]]

            blank = ("() => ['[data-attach-set]', '[data-attach-attempt]', '[data-attach-label]']"
                     ".every((selector) => document.querySelector('#detailContent ' + selector)?.value === '')")

            choose_attach()
            refuse["upload"] = True
            page.locator("#detailContent input[type=file]").set_input_files(str(picture))
            settles("() => document.getElementById('createStatus').textContent.includes('refused by the test')"
                    " && !state.loadInFlight", "the refused upload was never reported")
            redraw()
            assert attach_options() == CHOSEN and shots() == [], f"a failed attach lost the options: {attach_options()}"

            refuse["upload"] = False
            page.locator("#detailContent input[type=file]").set_input_files(str(picture))
            settles(blank, "the options stayed filled after the attach")
            assert attach_options() == BLANK, attach_options()
            assert len(shots()) == 1 and "attempt" in shots()[0] and "zoom" in shots()[0], shots()

            # The same after a pasted picture.
            choose_attach()
            page.locator("#detailContent [data-attach-label]").focus()
            page.evaluate(create_clipboard_png_payload())
            settles(blank, "the options stayed filled after the paste")
            assert len(shots()) == 2 and "zoom" in shots()[1], shots()
            redraw()
            assert attach_options() == BLANK, f"used options came back: {attach_options()}"
            assert page_errors == [], page_errors
        finally:
            browser.close()


def main() -> int:
    sync_playwright = load_playwright()
    with sync_playwright() as playwright:
        run_browser_check(playwright)
    print("detail_redraw_inputs_browser_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
