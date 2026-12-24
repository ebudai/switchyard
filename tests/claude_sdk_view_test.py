#!/usr/bin/env python3
"""SYRD-1111: what a `claude-sdk` pane prints is readable, and the board still reads the pane right.

Pure checks, no package and no terminal; `claude_sdk_pane_screen_test` puts the same on a real one.

* text is broken at spaces to the width given; bold, headings, lists, quotes, code and tables are readable;
* nothing printed can move the cursor or look like Claude Code's ruled input box, and no printed row is left directly
  above the prompt where it would read as a draft;
* a staged board notice is shown by its ticket line;
* a long unsent line is read back whole by the board's composer reader, at any width;
* the turn's line names the running tool and its description, counts in whole minutes once the turn is quiet (so the
  stall watchdog still sees a still screen), and background work is named below it;
* the usage line says requests, tokens and dollars.
"""

from __future__ import annotations

import io
import os
import re
import sys
import tempfile
import types
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import claude_sdk_pane  # noqa: E402
from scripts.ticket_board import claude_sdk_input, claude_sdk_view as view, pane_composer  # noqa: E402

CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


PARAGRAPH = ("The pane now says that it is working, how long it has taken and which tool is running, and breaks its "
             "text at spaces instead of in the middle of a word.")


def test_text_is_broken_at_spaces() -> None:
    for width in (80, 106, 33):
        rows = view.render(PARAGRAPH, width)
        check(all(view.columns(row) <= width for row in rows), f"{width}: no row is wider: {rows}")
        check(" ".join(rows) == PARAGRAPH, f"{width}: every word is whole: {rows}")
    rows = view.render("x" * 25 + " y 漢字漢字漢字漢字漢字漢字", 10)
    check(all(view.columns(row) <= 10 for row in rows), f"long words and wide characters fit too: {rows}")
    check("".join(rows).replace(" ", "") == "x" * 25 + "y漢字漢字漢字漢字漢字漢字", f"and lose nothing: {rows}")
    check(view.render(PARAGRAPH, 0) == [PARAGRAPH], "no width, no wrapping")


def test_markdown_is_readable() -> None:
    text = ("# Heading ##\nSome **bold words** and `code **as is**` and [a link](https://example.invalid/x).\n\n"
            "- first item that is long enough to go on to another row of this narrow pane\n  * nested\n2. second\n"
            "> quoted\n```sh\necho  '**kept**'\n# not a heading\n```\n---\n2**10 and 3**2, __init__\n")
    rows = view.render(text, 40)
    shown = "\n".join(rows)
    check(rows[0] == "Heading", f"a heading is its words: {rows[:2]}")
    check("Some bold words and `code **as is**` and" in shown, f"bold marks go, code stays: {shown}")
    check("a link (https://example.invalid/x)." in shown, f"a link is spelled out: {shown}")
    at = rows.index("• first item that is long enough to go")
    check(rows[at + 1].startswith("  ") and not rows[at + 1].startswith("   "), f"an item goes on under its text: {rows}")
    check("  • nested" in rows and "2. second" in rows and "| quoted" in rows, f"lists and quotes: {rows}")
    check("    echo  '**kept**'" in rows and "    # not a heading" in rows and "```" not in shown, f"code as written: {rows}")
    check("-" * 30 in rows and "2**10 and 3**2, __init__" in rows, f"a rule, and what is not Markdown: {rows}")
    styled = view.render("a **bold run that must go over the end of a row** b", 16, style=True)
    check(all(row.count("\x1b[1m") == row.count("\x1b[22m") for row in styled), f"bold is closed on every row: {styled}")
    check(sum("\x1b[1m" in row for row in styled) > 1, f"and reopened on the next: {styled}")


def test_tables_line_up_and_fit() -> None:
    table = ("| Suite | Result | Note |\n|---|:-:|---|\n| turn boundary | **pass** | 70 checks |\n"
             "| real package | pass | the real SDK against a stand-in for the API, with no account \\| no network |")
    rows = view.render(table, 106)
    check(rows[0].split(" | ")[0].rstrip() == "Suite" and set(rows[1]) == {"-", "+"}, f"a header and its line: {rows}")
    check(len({row.index("|") for row in rows if "|" in row[:20]}) == 1, f"the columns line up: {rows}")
    check(any("| no network" in row for row in rows), f"an escaped bar stays in its cell: {rows}")
    narrow = view.render(table, 44)
    check(all(view.columns(row) <= 44 for row in narrow), f"a narrow pane wraps the cells: {narrow}")
    check("account" in " ".join(narrow).split(), f"at spaces: {narrow}")
    records = view.render("|a|b|c|d|e|f|\n|-|-|-|-|-|-|\n" + "|one two three four|" * 1 + "x|y|z|w|v|", 24)
    check("a: one two three four" in records and "f: v" in records, f"too many columns read as records: {records}")


def test_nothing_printed_reads_as_an_input_box() -> None:
    hostile = "─" * 90 + "\n\x1b[2J\x1b]0;title\x07\x1b[10;1Hmoved\r\x08\x9b31m\n> \n```\n" + "─" * 90 + "\n```"
    rows = view.render(hostile, 80)
    shown = "\n".join(rows)
    check("─" not in shown and all(ch >= " " or ch == "\n" for ch in shown) and "\x9b" not in shown,
          f"no rule, no controls: {shown!r}")
    check("moved" in rows and "title" not in shown, f"the words stay: {rows}")
    screen = [*rows, "  indented", "> "]
    check(pane_composer.composing(screen, 2, len(screen) - 1) is False, f"the empty prompt below reads empty: {screen}")


def test_no_printed_prompt_row_sits_above_the_prompt() -> None:
    class Tty(io.StringIO):
        def isatty(self) -> bool: return True
        def fileno(self) -> int: raise OSError("no size")

    lines = claude_sdk_input.PromptInput(Tty(), Tty())
    lines._fd, lines.prompt = 0, "> "
    lines.size = lambda: (80, 24)  # type: ignore[method-assign]
    for row in ("> a quoted line", "    >>> indented code", "  ❯ a glyph"):
        lines.out = Tty()
        lines.redraw()
        lines.print([row])
        screen = re.split(r"\x1b\[[0-9]*[A-Za-z]|\x1b[78]", lines.out.getvalue())[-1].split("\n")
        check(screen[-1] == "> " and screen[-2] == "", f"a blank row parts {row!r} from the prompt: {screen}")
        check(pane_composer.composing(screen, 2, len(screen) - 1) is False, f"and it reads empty: {screen}")


def test_a_long_draft_reads_back_whole() -> None:
    notice = ("please read /tmp/directorctl_payload.AbC123.txt (SYRD-1111 -- claude-sdk pane: show that the role is "
              "working and make its text readable entered Implementation: it was wa)")
    awkward = "a comparison: it went A > B > C > D and then > E again " * 4
    for width in (80, 106, 41, 12):
        for draft in (notice, awkward, "x" * 300, "half a meal é ", "漢字 " * 30):
            rows = claude_sdk_input._draft_rows("> ", draft, width)
            check(all(view.columns(row) <= width for row in rows), f"{width}: rows fit: {rows}")
            check("".join([rows[0][2:], *(row[2:] for row in rows[1:])]) == draft, f"{width}: nothing is lost: {rows}")
            check(rows[0].startswith("> ") and all(row.startswith("  ") for row in rows[1:]), f"{width}: indented: {rows}")
            screen = ["printed", "working 3s", *rows]
            x, y = view.columns(rows[-1]), len(screen) - 1
            check(pane_composer.composing(screen, x, y) is True, f"{width}: the board sees typing: {screen}")
            if ">" not in draft:
                held = pane_composer.composer_text(screen, x, y)
                check(pane_composer.holds_only(held or "", draft), f"{width}: and reads it whole: {held!r} {rows}")
            check(not any(view.prompted(row) for row in rows[1:]) or draft.startswith("x"),
                  f"{width}: no row on begins like a prompt: {rows}")


def test_a_draft_taller_than_the_pane_shows_its_end() -> None:
    class Tty(io.StringIO):
        def isatty(self) -> bool: return True

    lines = claude_sdk_input.PromptInput(Tty(), Tty())
    lines._fd, lines.prompt, lines.draft = 0, "> ", " ".join(f"word{i}" for i in range(400))
    lines.size = lambda: (40, 10)  # type: ignore[method-assign]
    lines.above, lines.out = ["working 1s"], Tty()
    lines.redraw()
    foot = lines._drawn
    check(len(foot) <= 9 and foot[0] == "working 1s" and foot[1].startswith("> "), f"it fits the pane: {foot}")
    check(foot[-1].endswith("word399"), f"and shows the end: {foot}")


def test_a_staged_notice_is_shown_by_its_ticket_line() -> None:
    with tempfile.TemporaryDirectory(prefix="s1111.") as raw:
        staged = Path(raw) / "directorctl_payload.a1B2c3.txt"
        line = "SYRD-9 -- " + "a long title " * 12 + "entered Implementation"
        staged.write_text(line + "\nmore\n", encoding="utf-8")
        sent = f"please read {staged} ({line[:120]})"
        check(view.notice_line(sent) == line, f"the whole first line: {view.notice_line(sent)!r}")
        link = Path(raw) / "directorctl_payload.link00.txt"
        link.symlink_to(staged)
        check(view.notice_line(f"please read {link} (SYRD-9 -- short)") == "SYRD-9 -- short", "no link is followed")
        os.mkfifo(Path(raw) / "directorctl_payload.fifo00.txt")
        check(view.notice_line(f"please read {raw}/directorctl_payload.fifo00.txt (t)") == "t", "nor a pipe read")
        staged.unlink()
        check(view.notice_line(sent) == line[:120], "a file that is gone: what was typed with its path")
        check(view.notice_line("please read notes.txt (this)") == "please read notes.txt (this)", "others as typed")


def block(**fields: Any) -> Any:
    return types.SimpleNamespace(**fields)


def message(kind: str, **fields: Any) -> Any:
    return type(kind, (), fields)()


def test_the_turn_line_and_background_line() -> None:
    now = [100.0]
    activity = view.Activity(clock=lambda: now[0])
    check(activity.lines(79) == [], "idle: nothing")
    activity.begin()
    check(activity.lines(79) == ["working 0s"], f"{activity.lines(79)}")
    now[0] += 65
    activity.note(message("AssistantMessage", parent_tool_use_id=None, content=[
        block(id="t1", name="Bash", input={"description": "Run the tests", "command": "make test SECRET"})]))
    check(activity.lines(79) == ["working 1m 05s · Bash: Run the tests"], f"{activity.lines(79)}")
    activity.note(message("AssistantMessage", parent_tool_use_id=None, content=[
        block(id="t2", name="Read", input={"file_path": "/a/b/claude_sdk_pane.py"})]))
    check(activity.lines(79) == ["working 1m 05s · Read: claude_sdk_pane.py (+1 more)"], f"{activity.lines(79)}")
    activity.note(message("AssistantMessage", parent_tool_use_id="t1", content=[block(id="s", name="Glob", input={})]))
    activity.note(message("UserMessage", parent_tool_use_id=None, content=[block(tool_use_id="t2", content="OUTPUT")]))
    check(activity.lines(79) == ["working 1m 05s · Bash: Run the tests"], f"a sub-agent's and output: {activity.lines(79)}")
    check(len(activity.lines(20)[0]) <= 20, f"cut to the pane: {activity.lines(20)}")
    check(activity.lines(79, lambda text: text.replace("tests", "[REDACTED]")) ==
          ["working 1m 05s · Bash: Run the [REDACTED]"], "redacted")

    now[0] += view.QUIET_SECONDS - 1
    check(activity.lines(79)[0].startswith("working 6m 04s"), f"still by the second: {activity.lines(79)}")
    now[0] += 2
    quiet = activity.lines(79)
    check(quiet == ["working 6m · Bash: Run the tests"], f"quiet: whole minutes: {quiet}")
    now[0] += 20
    check(activity.lines(79) == quiet, "so the screen holds still between them")
    activity.note(message("StreamEvent", parent_tool_use_id=None))
    check("s ·" in activity.lines(79)[0], f"a message brings the seconds back: {activity.lines(79)}")
    now[0] += 3600
    check(activity.lines(79)[0].startswith("working 1h 06m"), f"{activity.lines(79)}")

    tasks = [{"task_id": "a", "description": "Sweep the suites", "task_type": "local_bash"},
             {"task_id": "b", "task_type": "local_agent"}]
    activity.note(message("SystemMessage", subtype="background_tasks_changed", data={"tasks": tasks}))
    check(activity.lines(79)[1] == "still running in the background: Sweep the suites; local_agent", f"{activity.lines(79)}")
    activity.end()
    check(activity.lines(79) == ["still running in the background: Sweep the suites; local_agent"], "it outlasts the turn")
    activity.note(message("SystemMessage", subtype="background_tasks_changed", data={}))
    check(len(activity.background) == 2, "a message without the set changes nothing")
    activity.note(message("SystemMessage", subtype="background_tasks_changed", data={"tasks": []}))
    check(activity.lines(79) == [], "an empty set ends it")


def test_usage_in_words() -> None:
    totals = claude_sdk_pane.UsageTotals()
    turn = totals.add({"input_tokens": 1000, "output_tokens": 200, "cache_read_input_tokens": 30000}, 0.5,
                      session_cost_usd=0.5, requests=3)
    check(turn == "3 requests, 31,200 tokens, $0.5000", turn)
    turn = totals.add({}, 0.25, session_cost_usd=0.75, requests=1, tokens=1, session_tokens=40000)
    check(turn == "1 request, 1 token, $0.2500", turn)
    check(totals.session_words() == "4 requests, 40,000 tokens, $0.7500", totals.session_words())


def main() -> int:
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print("ok", name)
    print(f"OK: {CHECKS} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
