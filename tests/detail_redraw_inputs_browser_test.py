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
from tests.browser_waits import HANG_GUARD_MS, NO_LIVE_UPDATES, PAST_FIVE_SECONDS, late, until  # noqa: E402 - SYRD-1336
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
  for (const end = Date.now() + HANG_GUARD; Date.now() < end;) {
    if (state.complexityAnswer && state.complexityAnswer.text.includes('refused by the test')) {
      return document.querySelector('#detailContent [data-complexity-panel] > .meta')?.textContent ?? null;
    }
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
  return 'no answer';
}""".replace("HANG_GUARD", str(HANG_GUARD_MS))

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
            page.set_default_timeout(HANG_GUARD_MS)
            # The redraws here are the ones this suite asks for.
            page.add_init_script(NO_LIVE_UPDATES)
            page_errors: list[str] = []
            asked_saves: list[str] = []
            page.on("request", lambda request: asked_saves.append(request.url)
                    if request.url.endswith("/actions/set_complexity") else None)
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
                    clear = sent.get("clear", False)
                    ticket["complexity"] = {"level": None if clear else sent["complexity"],
                                            "reason": "" if clear else sent["reason"].strip(),
                                            "allow_fable": sent["allow_fable"]}
                    harness.app._touch(ticket)
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({"ticket": ticket}))

                if hold_saves["on"]:
                    held_saves.append(answer)  # given when the check releases it
                    return
                time.sleep(ANSWER_HOLD_SECONDS)
                answer()

            def release_saves() -> None:
                # SYRD-1336: "Saving..." is on the line before the save has reached the board; wait for the save itself.
                until(page, lambda: held_saves, "no save is held to be answered")
                while held_saves:
                    held_saves.pop(0)()

            def upload(route: Any) -> None:
                if refuse["upload"]:
                    route.fulfill(status=500, content_type="text/plain", body="refused by the test")
                else:
                    route.continue_()

            hold_board = {"on": False}
            held_boards: list[Callable[[], None]] = []

            def board_load(route: Any) -> None:
                if not hold_board["on"]:
                    route.continue_()
                    return
                hold_board["on"] = False
                before = route.fetch()  # the board as it is now, given to the page when the check says
                held_boards.append(lambda: route.fulfill(response=before))

            page.route("**/api/board", board_load)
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
                page.wait_for_function("(node) => !node.isConnected", arg=old)

            def settles(expression: str, what: str) -> None:
                try:
                    page.wait_for_function(expression)
                except Exception as exc:  # noqa: BLE001 - a wait that runs out is this check failing
                    line = page.evaluate("() => document.querySelector('#detailContent [data-complexity-panel] > .meta')"
                                         "?.textContent ?? null")
                    raise AssertionError(f"{what}: saves asked {len(asked_saves)}, line {line!r}, {values()}") from exc

            page.goto(harness.url, wait_until="domcontentloaded")
            page.locator(".card", has=page.locator(".card-id", has_text="PGU-601")).click()
            page.locator(".detail-modal").wait_for()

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

            # SYRD-1336: a slow computer's answer, later than this suite once waited for one.
            late(page, "/actions/set_complexity", PAST_FIVE_SECONDS)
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

            # SYRD-1311: text typed while a save is held stays in its field, typed before a redraw and after one. The
            # save still takes the field it did not change, and the answer does not say "Saved." beside what was not saved.
            partly = "Part saved: a field changed while the save was under way."

            def press_held_save() -> None:
                """Press Save and wait until that save is held at the stand-in board, not only said on the line."""
                before = len(held_saves)
                save.click()
                settles(f"{line_text} === 'Saving...'", "the save never said it was saving")
                until(page, lambda: len(held_saves) == before + 1, "the save never reached the board")

            def held_save(typed_after_redraw: bool, sent: str, typed: str) -> None:
                level_field.select_option("1")
                reason_field.fill(sent)
                hold_saves["on"] = True
                press_held_save()
                if typed_after_redraw:
                    redraw()
                    page.locator("#detailContent [data-draft-key='complexityReason']").fill(typed)
                else:
                    reason_field.fill(typed)
                    redraw()
                release_saves()
                hold_saves["on"] = False
                settles(f"{line_text} === '{partly}'", "the answer did not say what was saved")
                page.evaluate(FRESH_LOAD)
                assert complexity() == ("1", typed, False), f"typed text was taken over by the save: {complexity()}"
                assert answer.inner_text() == partly, f"the answer named a saved value that is not shown: {answer.inner_text()!r}"
                board = harness.app.tickets["PGU-601"]["complexity"]
                assert (board["level"], board["reason"]) == (1, sent), f"the board did not take what was sent: {board}"
                page.evaluate("() => document.activeElement?.blur()")

            held_save(False, "one, sent", "one, sent, typed before a redraw")
            held_save(True, "two, sent", "two, sent, typed after a redraw")
            assert answer.inner_text() == partly, f"the answer did not stay: {answer.inner_text()!r}"

            # SYRD-1311 (kick-back): a change made during a held save, with no redraw before it, is kept; what is sent is
            # read at the press. Each visit starts from the board, so every scenario begins with the same values.
            def reset_to(level: int, reason: str) -> None:
                harness.app.tickets["PGU-601"]["complexity"] = {"level": level, "reason": reason, "allow_fable": False}
                harness.app._touch(harness.app.tickets["PGU-601"])
                page.evaluate(FRESH_LOAD)  # the page draws the board it has loaded, so load it first
                open_ticket("PGU-602")
                open_ticket("PGU-601")
                assert complexity() == (str(level), reason, False), complexity()

            def hold_then_save() -> None:
                hold_saves["on"] = True
                press_held_save()

            def release_and_settle(answer_text: str) -> None:
                release_saves()
                hold_saves["on"] = False
                settles(f"{line_text} === '{answer_text}'", f"the answer did not say {answer_text!r}")
                page.evaluate(FRESH_LOAD)

            # Allow Fable ticked during the save, focus moved away: the tick stays, the level and reason are saved.
            reset_to(1, "one, sent")
            level_field.select_option("2")
            reason_field.fill("two, sent")
            hold_then_save()
            fable_field.check()
            reason_field.click()
            release_and_settle(partly)
            assert complexity() == ("2", "two, sent", True), f"the tick made during the save was lost: {complexity()}"
            assert harness.app.tickets["PGU-601"]["complexity"]["allow_fable"] is False, "the board took a tick the save did not send"

            # The level changed during the save, focus moved away: the level stays as typed.
            reset_to(1, "one, sent")
            level_field.select_option("2")
            reason_field.fill("two, sent")
            hold_then_save()
            level_field.select_option("3")
            reason_field.click()
            release_and_settle(partly)
            assert complexity() == ("3", "two, sent", False), f"the level typed during the save was lost: {complexity()}"
            assert harness.app.tickets["PGU-601"]["complexity"]["level"] == 2, "the board did not take the level that was sent"

            # 601 saved, then 602 opened before the answer: 602 is drawn from the board, with its own new values.
            reset_to(1, "one, sent")
            level_field.select_option("2")
            reason_field.fill("alpha")
            hold_then_save()
            harness.app.tickets["PGU-602"]["complexity"] = {"level": 3, "reason": "board new", "allow_fable": False}
            harness.app._touch(harness.app.tickets["PGU-602"])
            page.evaluate(FRESH_LOAD)
            open_ticket("PGU-602")
            release_saves()
            hold_saves["on"] = False
            settles("() => state.complexityAnswer?.text === 'Saved.'", "the answer for 601 never came")
            page.evaluate(FRESH_LOAD)
            page.evaluate(FRESH_LOAD)
            assert complexity() == ("3", "board new", False), f"602 was drawn with what 601's save changed: {complexity()}"
            assert (harness.app.tickets["PGU-601"]["complexity"]["level"], harness.app.tickets["PGU-601"]["complexity"]["reason"]) == (2, "alpha")

            # 601 left during the save and opened again before the answer: the page shows the board, and the answer
            # says what was saved, with no edit of the person's to keep.
            reset_to(1, "old one")
            level_field.select_option("2")
            reason_field.fill("two")
            hold_then_save()
            open_ticket("PGU-602")
            open_ticket("PGU-601")
            assert complexity() == ("1", "old one", False), f"the returned page did not show the board: {complexity()}"
            release_saves()
            hold_saves["on"] = False
            settles(f"{line_text} === 'Saved.'", "the answer did not say 'Saved.' on the returned page")
            page.evaluate(FRESH_LOAD)
            assert complexity() == ("2", "two", False), f"the returned page kept the old values over the saved ones: {complexity()}"

            # The level set back to what it was before the save, during the save, then a redraw: the person changed it,
            # so the change stays through the redraw and the answer.
            reset_to(1, "one, sent")
            level_field.select_option("2")
            reason_field.fill("two")
            hold_then_save()
            level_field.select_option("1")
            redraw()
            release_and_settle(partly)
            assert complexity() == ("1", "two", False), f"a change back to the old level was taken by the save: {complexity()}"
            assert harness.app.tickets["PGU-601"]["complexity"]["level"] == 2, "the board did not take the level that was sent"

            # SYRD-1311 (second kick-back): a comment posted during the save clears the draft and stays on the ticket, so
            # it takes nothing from what was typed since the press.
            reset_to(1, "one, sent")
            level_field.select_option("2")
            reason_field.fill("two")
            hold_then_save()
            reason_field.fill("two, and more")
            page.locator("#detailContent [data-draft-key='commentText']").fill("noted during the save")
            drawn = page.locator("#detailContent .detail-box").element_handle()
            page.locator("#detailContent").get_by_role("button", name="Add Comment").click()
            page.wait_for_function("(node) => !node.isConnected", arg=drawn)
            release_and_settle(partly)
            assert complexity() == ("2", "two, and more", False), f"a comment during the save lost the typing: {complexity()}"

            # A second press that the board refuses leaves the first save its own count of what was typed since.
            reset_to(1, "one, sent")
            level_field.select_option("2")
            reason_field.fill("two")
            hold_then_save()
            reason_field.fill("three")
            refuse["complexity"] = True
            save.click()
            settles(f"{line_text} === 'Saving...'", "the second save never said it was saving")
            until(page, lambda: len(held_saves) == 2, lambda: f"both saves should be held: {len(held_saves)}")
            refuse["complexity"] = False  # read when the save reaches the stand-in board, so only now
            held_saves.pop()()  # the second is refused first
            settles(f"{line_text} === 'refused by the test'", "the refusal did not reach the line")
            release_and_settle(partly)
            assert complexity() == ("2", "three", False), f"a refused second press lost the typing: {complexity()}"

            # The answer to an earlier press that arrives after a later one's changes nothing.
            reset_to(1, "one, sent")
            level_field.select_option("2")
            reason_field.fill("two")
            hold_then_save()
            reason_field.fill("three")
            save.click()
            until(page, lambda: len(held_saves) == 2, lambda: f"both saves should be held: {len(held_saves)}")
            held_saves.pop()()
            settles(f"{line_text} === 'Saved.'", "the later save was not answered")
            reason_field.focus()  # a redraw keeps what the focused field shows, so a stale value put there would stay
            with page.expect_response("**/actions/set_complexity"):
                release_saves()
            hold_saves["on"] = False
            page.wait_for_timeout(200)
            # The stand-in board takes a save when it answers; a board takes them in press order, so it holds "three".
            harness.app.tickets["PGU-601"]["complexity"] = {"level": 2, "reason": "three", "allow_fable": False}
            harness.app._touch(harness.app.tickets["PGU-601"])
            assert answer.inner_text() == "Saved.", f"an older answer changed the line: {answer.inner_text()!r}"
            page.evaluate(FRESH_LOAD)
            assert complexity() == ("2", "three", False), f"an older answer changed the fields: {complexity()}"

            # Typed back, with a second press under way, to what the first press sent: the first answer does not let go of
            # it, so the second, which sent something else, does not take it.
            reset_to(1, "one, sent")
            level_field.select_option("2")
            reason_field.fill("two")
            hold_then_save()
            reason_field.fill("three")
            save.click()
            until(page, lambda: len(held_saves) == 2, lambda: f"both saves should be held: {len(held_saves)}")
            reason_field.fill("two")
            with page.expect_response("**/actions/set_complexity"):
                held_saves.pop(0)()
            page.wait_for_timeout(200)
            release_and_settle(partly)
            assert complexity() == ("2", "two", False), f"the first answer let go of what was typed: {complexity()}"

            # A later save that carried what was typed lets it go: the board's next change shows.
            def board_moves_on(reason: str) -> None:
                board = harness.app.tickets["PGU-601"]
                board["complexity"] = {**board["complexity"], "reason": reason}
                harness.app._touch(board)
                page.evaluate(FRESH_LOAD)

            reset_to(1, "one, sent")
            level_field.select_option("2")
            reason_field.fill("two")
            hold_then_save()
            reason_field.fill("three")
            release_and_settle(partly)
            hold_then_save()
            release_and_settle("Saved.")
            page.evaluate("() => document.activeElement?.blur()")
            board_moves_on("board moved on")
            assert complexity() == ("2", "board moved on", False), f"a saved value stayed over the board: {complexity()}"

            # Typed and put back with no save under way follows the board, as before.
            reset_to(1, "one, sent")
            reason_field.fill("something else")
            reason_field.fill("one, sent")
            page.evaluate("() => document.activeElement?.blur()")
            board_moves_on("board moved on")
            assert complexity() == ("1", "board moved on", False), f"an untouched value stayed over the board: {complexity()}"

            # Typed during the save and then put back to what was sent: everything shown is saved.
            reset_to(1, "one, sent")
            level_field.select_option("2")
            reason_field.fill("two")
            hold_then_save()
            reason_field.fill("two, and more")
            reason_field.fill("two")
            release_and_settle("Saved.")
            assert complexity() == ("2", "two", False), complexity()

            # Typed, then left: the next visit starts with the board, however the ticket was left.
            for leave in (lambda: open_ticket("PGU-602"), lambda: page.evaluate("() => closeDetail()")):
                reset_to(1, "old one")
                level_field.select_option("2")
                reason_field.fill("two")
                hold_then_save()
                reason_field.fill("two, then more")
                leave()
                open_ticket("PGU-601")
                assert complexity() == ("1", "old one", False), complexity()
                release_and_settle("Saved.")
                assert complexity() == ("2", "two", False), f"what was typed before leaving came back: {complexity()}"

            # The board can have taken the save, and the page be drawn with it, before the answer: the level typed back
            # to what the board said before stays.
            reset_to(1, "one, sent")
            level_field.select_option("2")
            reason_field.fill("two")
            hold_then_save()
            level_field.select_option("1")
            harness.app.tickets["PGU-601"]["complexity"] = {"level": 2, "reason": "two", "allow_fable": False}
            harness.app._touch(harness.app.tickets["PGU-601"])
            redraw()
            assert complexity() == ("1", "two", False), f"a redraw before the answer lost the typing: {complexity()}"
            release_and_settle(partly)
            assert complexity() == ("1", "two", False), complexity()

            # A board load from before the save, answered after it, draws the old values once more: what was typed stays.
            reset_to(1, "one, sent")
            level_field.select_option("2")
            reason_field.fill("two")
            hold_then_save()
            level_field.select_option("1")
            hold_board["on"] = True
            page.evaluate("() => { void requestBoardReload(); }")
            until(page, lambda: held_boards, "the board load was never held")
            release_saves()
            hold_saves["on"] = False
            settles(f"{line_text} === '{partly}'", "the answer did not say what was saved")
            held_boards.pop()()
            page.evaluate(FRESH_LOAD)
            assert complexity() == ("1", "two", False), f"a load from before the save lost the typing: {complexity()}"

            # A clear stores no reason, so the field empties and the answer is "Saved.".
            reset_to(2, "to be cleared")
            level_field.select_option("")
            hold_then_save()
            reason_field.fill("")  # emptied during the save: what the board will hold, so nothing is left unsaved
            release_and_settle("Saved.")
            assert complexity() == ("", "", False), f"a clear left the sent reason in the field: {complexity()}"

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
