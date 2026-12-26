#!/usr/bin/env python3
"""SYRD-1183: what the listener's activity gate says of a pane whose record does not settle whether a turn runs.

The screens are the ones the real CLIs drew (tests/fixtures/syrd1128_agy_interrupt.json, syrd1128_codex_screens.json,
syrd756_interrupt_screens.json, syrd1183_states.json); tmux, the clock and the records are stood in for. The same gate through a real listener,
tmux and board: tests/listener_turn_screen_live_test.py.

* A turn the screen shows holds the pane, whatever the record says or how old it is, and the record is left alone.
* An interrupted turn's pane is served: agy's too, whose record never ends by itself.
* What cannot be told holds: a live turn under the shortcut help or in a narrow pane, a footer nobody has seen, Codex 0.166
  with a prompt nothing ended.
* Words that quote Codex's status row are no turn.
* A shown turn is told from one capture: no wait for the screen to move.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]
for _name in [key for key in os.environ if key.startswith(("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL"))]:
    del os.environ[_name]

from scripts.ticket_board import notify_listener as nl, turn_screen  # noqa: E402

CHECKS = 0
FIXTURES = ROOT / "tests" / "fixtures"
AGY = json.loads((FIXTURES / "syrd1128_agy_interrupt.json").read_text())["screens"]
CODEX = json.loads((FIXTURES / "syrd1128_codex_screens.json").read_text())["screens"]
OLDER = json.loads((FIXTURES / "syrd756_interrupt_screens.json").read_text())["screens"]
#: The states a person can leave a pane in: help open, messages waiting, a narrow pane, a quoted status row.
STATES = json.loads((FIXTURES / "syrd1183_states.json").read_text())["screens"]
TARGET = "pgu-main:0.0"
T0 = 1_798_000_000.0
AGE = 600.0
#: Each CLI after its turn was interrupted.
ENDED = {"agy": AGY["interrupted_answer"], "codex": CODEX["interrupted"], "claude": OLDER["claude"]["interrupted"]}
SOURCES = {"codex": "codex.UserPromptSubmit", "claude": "claude.UserPromptSubmit", "agy": "gemini.PreInvocation"}


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def look(cli: str, screen: dict, *, record: tuple[str, str] | None = None, age: float = AGE,
         during: Callable[[Any], None] | None = None, later: tuple[int, dict] | None = None, unreadable: str = "") -> dict:
    """One full look of the gate at a pane showing `screen`. `during` acts once, as the first capture is taken.

    `later`: from that cursor read on, another screen. `unreadable`: the tmux question that fails.
    """
    state, source = record or ("busy", SOURCES[cli])
    captures, slept, cursors = [], [], []
    with tempfile.TemporaryDirectory(prefix="s1183.") as raw:
        store = nl.PaneHookStateStore(Path(raw))
        store.write(TARGET, state, source=source, now=T0 - age)
        before = store.read(TARGET)

        def tmux(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            out = ""
            if unreadable and any(unreadable in word for word in argv):
                raise subprocess.CalledProcessError(1, argv, "", "no server")
            if "cursor_x" in argv[-1]:
                cursors.append(argv)
            now = later[1] if later is not None and len(cursors) >= later[0] else screen
            if "capture-pane" in argv:
                captures.append(argv)
                out = "\n".join(now["rows"]) + "\n"
                if during is not None and len(captures) == 1:
                    during(store)
            elif "cursor_x" in argv[-1]:
                out = f"{now['cursor'][0]} {now['cursor'][1]} {max(46, len(now['rows']))}\n"
            return subprocess.CompletedProcess(argv, 0, out, "")

        gate = nl.PaneActivityGate(state_store=store, cursor_position_runner=tmux, capture_pane_runner=tmux, pane_pid_runner=tmux,
                                   process_table_reader=lambda: [], sleeper=slept.append, wall_time=lambda: T0,
                                   director_startup_hold_seconds=0, role_runtimes={"main": cli})
        busy = gate.is_busy(TARGET)
        after = store.read(TARGET)
        return {"busy": busy, "reason": gate.last_trace(TARGET).reason, "kept": after == before, "record": (after.state, after.source),
                "captures": len(captures), "waited": bool(slept)}


def replaced(screen: dict, old: str, new: str) -> dict:
    rows = [row.replace(old, new) for row in screen["rows"]]
    check(rows != screen["rows"], f"{old!r} is on the screen")
    return {**screen, "rows": rows}


def holds(name: str, seen: dict, reason: str) -> None:
    check(seen["busy"] and seen["reason"] == reason and seen["kept"], f"{name}: held as {reason}, its record left alone: {seen}")


def test_a_turn_on_the_screen_holds() -> None:
    shown = {"Codex, a paused answer": ("codex", CODEX["answer paused"]),
             "Codex, a paused answer at 40 columns": ("codex", CODEX["answer paused, 40 columns"]),
             "Codex, nothing answered yet": ("codex", CODEX["nothing answered yet"]),
             "Claude Code, a paused turn": ("claude", OLDER["claude"]["busy"])}
    for name, (cli, screen) in shown.items():
        for age in (AGE, 6 * 3600.0):
            seen = look(cli, screen, age=age)
            holds(f"{name}, busy for {age:.0f} s", seen, "turn_on_screen")
            # Codex's pane is captured once more, for a turn that ended on its capacity error (SYRD-594).
            check(seen["captures"] == (2 if cli == "codex" else 1) and not seen["waited"], f"{name}: told with no wait: {seen}")
        # An older listener wrote idle over it; a Stop hook of the turn before is the other way to such a record.
        for source in ("listener.stale_codex_busy_recovery", f"{cli}.Stop"):
            holds(f"{name}, its record idle by {source}", look(cli, screen, record=("idle", source)), "turn_on_screen")
    holds("Codex, a draft typed into a live turn", look("codex", CODEX["answer paused, a draft typed"]), "human_composing")


def test_a_turn_that_was_interrupted_is_served() -> None:
    for name, screen in (("an answer", AGY["interrupted_answer"]), ("a command", AGY["interrupted_command"])):
        seen = look("agy", screen)
        check(not seen["busy"] and seen["reason"] == "stale_agy_busy" and seen["kept"],
              f"agy, {name} interrupted: served, its record left for the watchdog and the next turn: {seen}")
    seen = look("claude", OLDER["claude"]["interrupted"])
    check(not seen["busy"] and seen["reason"] == "stale_claude_busy" and seen["kept"], f"Claude Code, as before: {seen}")
    # Codex's status line names a conversation by its first prompt, which may say the footer's own words.
    named = replaced(CODEX["interrupted"], "PROBE-BUSY please start on the long task", "does esc to interrupt work")
    for name, screen in (("today's", CODEX["interrupted"]), ("0.166", OLDER["codex"]["interrupted"]), ("a conversation so named", named)):
        seen = look("codex", screen)
        check(not seen["busy"] and seen["reason"] == "stale_codex_busy_recovered"
              and seen["record"] == ("idle", "listener.stale_codex_busy_recovery"), f"Codex, {name}: recovered: {seen}")
        check(not look("codex", screen, record=("idle", "codex.Stop"))["busy"], f"Codex, {name}: idle after its Stop hook")
    check(not any(row.startswith("■ ") for row in CODEX["resumed"]["rows"]) and any(row.startswith("› ") for row in CODEX["resumed"]["rows"]),
          "the resumed conversation shows a prompt it was given and no line that ended its turn")
    seen = look("codex", CODEX["resumed"])
    check(seen["reason"] == "stale_codex_busy_recovered", f"Codex, today's footer needs no such line: it would show a turn: {seen}")
    for cli, screen in ENDED.items():
        holds(f"{cli}, its record a minute old", look(cli, screen, age=60), "hook_busy")


def test_what_cannot_be_told_holds() -> None:
    for name in ("answering", "command", "background"):
        holds(f"agy, {name}", look("agy", AGY[name]), "hook_busy")
    interrupted = AGY["interrupted_answer"]
    x, y = interrupted["cursor"]
    drafted = {"rows": [row + "half a word" if at == y else row for at, row in enumerate(interrupted["rows"])], "cursor": [x + 11, y]}
    holds("agy, a draft", look("agy", drafted), "human_composing")
    holds("agy, a footer nobody has seen", look("agy", replaced(interrupted, "? for shortcuts", "something new")), "hook_busy")
    holds("Codex 0.166, a paused answer", look("codex", OLDER["codex"]["busy"]), "hook_busy")
    check(look("agy", {"rows": [], "cursor": [0, 0]})["busy"], "agy, an empty screen")
    for cli, screen in ENDED.items():
        for question in ("cursor_x", "capture-pane"):
            holds(f"{cli}, tmux not answering {question}", look(cli, screen, unreadable=question), "cursor_state_unavailable")
    check(look("hermes", OLDER["hermes"]["idle"], record=("busy", "hermes.pre_llm_call"))["reason"] == "hook_busy",
          "a CLI whose screen nobody measured keeps its record's word")


def after(cli: str, words: str) -> dict[str, dict]:
    """The recorded states of `cli` whose name says `words`."""
    found = {name: screen for name, screen in STATES.items() if name.startswith(f"{cli}, ") and words in name}
    check(found, f"{cli}: {words!r} was recorded")
    return found


def test_the_states_a_person_leaves_a_turn_in_hold() -> None:
    """The status row stands higher when messages wait under it, and is cut in a narrow pane; help hides it and the footer."""
    row = {**after("codex", "waiting: busy"), **after("claude", "text: busy")}
    for name, screen in row.items():
        cli = name.split(",")[0]
        told = "help open" not in name and not (cli == "claude" and any(at in name for at in ("44 c", "36 c", "28 c", "22 c")))
        holds(name, look(cli, screen), "turn_on_screen" if told else "hook_busy")
        if told:
            holds(f"{name}, its record idle", look(cli, screen, record=("idle", f"{cli}.Stop")), "turn_on_screen")
    for name, screen in after("codex", "text: busy, help open").items():
        holds(name, look("codex", screen), "hook_busy")
    # restart-role asks for a turn before it asks for a draft: one of two lines, the cursor on the second.
    waiting = STATES["codex, waiting: busy"]
    x, y = waiting["cursor"]
    check(turn_screen.shows_turn([*waiting["rows"][:y], "› half a", "  word", *waiting["rows"][y + 1:]], y + 1),
          "the status row is found above a draft of two lines")


def test_interrupted_turns_in_the_same_states_are_served() -> None:
    for cli in ("codex", "claude"):
        for name, screen in after(cli, "interrupted").items():
            seen = look(cli, screen)
            if cli == "claude" and "help open" in name:
                holds(f"{name}: nothing says that the turn ended", seen, "hook_busy")
            else:
                check(not seen["busy"], f"{name}: served: {seen}")


def test_a_quoted_status_row_is_no_turn() -> None:
    for name, screen in after("codex", "quote: ").items():
        check(any("esc to interrupt" in row for row in screen["rows"]), f"{name}: the words are on the screen")
        for record in (("idle", "codex.Stop"), ("busy", "codex.UserPromptSubmit")):
            seen = look("codex", screen, record=record)
            check(not seen["busy"], f"{name}, its record {record}: served: {seen}")


def test_codex_without_a_footer_it_is_known_by() -> None:
    """Only its own line about an interruption, under the last prompt it was given, ends the turn then."""
    unknown = replaced(CODEX["resumed"], "← for agents · ? for shortcuts", "something new")
    holds("Codex, a footer nobody has seen", look("codex", unknown), "hook_busy")
    paused, ended = OLDER["codex"]["busy"], OLDER["codex"]["interrupted"]
    at = max(n for n, row in enumerate(paused["rows"][:paused["cursor"][1]]) if row.startswith("› "))
    line = next(row for row in ended["rows"] if row.startswith("■ Conversation interrupted"))

    def put(rows: list[str], where: int) -> dict:
        return {"rows": [*paused["rows"][:where], *rows, *paused["rows"][where:]],
                "cursor": [paused["cursor"][0], paused["cursor"][1] + len(rows)]}

    holds("Codex 0.166, an earlier turn interrupted, this one paused", look("codex", put(["› before", "", line, ""], at)), "hook_busy")
    check(not look("codex", put([line, ""], at + 1))["busy"], "the same line under the last prompt ends it")
    refused = "■ '/clear' is disabled while a task is in progress."  # Codex's own words, from its program
    holds("Codex 0.166, a command refused during the turn", look("codex", put([refused, ""], at + 1)), "hook_busy")
    gone = {"rows": paused["rows"][at + 1:], "cursor": [paused["cursor"][0], paused["cursor"][1] - at - 1]}
    holds("Codex 0.166, its prompt scrolled away", look("codex", gone), "hook_busy")


def test_what_happens_during_the_wait_is_seen() -> None:
    """The gate waits between captures to see a screen move: a draft or a turn begun by its end holds the pane."""
    drafted, x = CODEX["interrupted"], CODEX["interrupted"]["cursor"][0]
    rows = list(drafted["rows"])
    rows[drafted["cursor"][1]] = "› half a word"
    for name, screen, reason in (("a draft", {"rows": rows, "cursor": [x + 11, drafted["cursor"][1]]}, "human_composing"),
                                 ("a turn", CODEX["answer paused"], "turn_on_screen")):
        # The third read of the cursor is the one after the wait: the capacity look and the one before the wait come first.
        holds(f"Codex, {name} begun during the wait", look("codex", CODEX["interrupted"], later=(3, screen)), reason)


def test_a_shown_turn_is_work_to_the_rest_of_the_listener() -> None:
    """It ends a composer hold and counts as work seen, as the record's own busy does; the board says it in words."""
    from scripts.ticket_board import composer_hold, pane_hold_words

    check(turn_screen.REASON in composer_hold.WORK_REASONS and turn_screen.REASON in nl.WORK_EVIDENCE_REASONS, "it is work")
    check(pane_hold_words.words(turn_screen.REASON) == "it is in the middle of a turn", pane_hold_words.words(turn_screen.REASON))


def test_a_hook_that_speaks_during_the_look_is_heard() -> None:
    """The record is read, then the screen: a prompt given between the two begins a turn the capture does not show yet."""
    for cli, screen in ENDED.items():
        seen = look(cli, screen, during=lambda store, cli=cli: store.write(TARGET, "busy", source=SOURCES[cli], now=T0))
        check(seen["busy"] and seen["record"] == ("busy", SOURCES[cli]), f"{cli}: held, and the new turn's record stands: {seen}")


def main() -> int:
    for test in (test_a_turn_on_the_screen_holds, test_a_turn_that_was_interrupted_is_served, test_what_cannot_be_told_holds,
                 test_the_states_a_person_leaves_a_turn_in_hold, test_interrupted_turns_in_the_same_states_are_served,
                 test_a_quoted_status_row_is_no_turn, test_codex_without_a_footer_it_is_known_by,
                 test_what_happens_during_the_wait_is_seen, test_a_shown_turn_is_work_to_the_rest_of_the_listener,
                 test_a_hook_that_speaks_during_the_look_is_heard):
        test()
    print(f"turn_screen_gate_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
