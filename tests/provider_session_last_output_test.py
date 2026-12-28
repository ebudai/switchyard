#!/usr/bin/env python3
"""SYRD-1159: what a provider printed just before it ended is shown.

The run loop asked whether the provider had ended before it read the terminal,
and other ways out of it did not read the terminal again, so a sign-in step could
lose the last line, often the one saying why it failed. Under load
`workflow_layout_owner_test` saw it: its stand-in's `refused stub:` line was
often missing.

The cases here run real programs on the real pty session, one for each way out
of the loop. Only the order is forced: the program speaks and ends exactly where
nothing used to read it.
"""

from __future__ import annotations

import live_boundary  # noqa: E402

live_boundary.isolate()  # no live home, pane store or runtime directory, here or in a child

import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import provider_session  # noqa: E402

CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class EndedBeforeItIsAsked(provider_session.PtyForegroundSession):
    """The real session; the program has ended before anybody asks whether it has."""

    def poll(self) -> int | None:
        self._process.wait(timeout=60)
        return super().poll()


class EndsOnItsExitInput(provider_session.PtyForegroundSession):
    """The real session; once the exit input is typed, the program has ended before the next look."""

    typed = False

    def write(self, text: str) -> None:
        super().write(text)
        self.typed = True

    def poll(self) -> int | None:
        if self.typed:
            self._process.wait(timeout=60)
        return super().poll()


def run(program: str, *, session_factory, complete_once_shown: str = "", sign_in_link=None, cli: str = "claude",
        shown: list[str] | None = None, printed: list[str] | None = None, **watch) -> tuple[bool, str]:
    shown = [] if shown is None else shown
    printed = [] if printed is None else printed

    def is_complete() -> bool:
        return bool(complete_once_shown) and complete_once_shown in "".join(shown)

    finished = provider_session.run_provider_first_run_session(
        cli=cli, args=[sys.executable, "-I", "-S", "-c", program], kwargs={}, is_complete=is_complete,
        watching=f"{cli} to record its setup", session_factory=session_factory, input_fd=None,
        output_write=shown.append, print_func=printed.append,
        purpose=provider_session.SETUP_PURPOSE_SIGN_IN, sign_in_link=sign_in_link, **watch)
    return finished, "".join(shown)


def test_the_one_line_of_a_program_that_exits_at_once_is_shown() -> None:
    finished, shown = run("import sys; print('refused stub: not signed in', file=sys.stderr); sys.exit(97)",
                          session_factory=EndedBeforeItIsAsked)
    check("refused stub: not signed in" in shown, f"the line the program ended on is shown: {shown!r}")
    check(finished is False, f"and the step is not finished: {finished}")


class RecordsWhatItIsFed:
    """In the sign-in link watcher's place: what of the provider's output reaches it."""

    fed = ""

    def feed(self, chunk: str, **_terminal) -> list[tuple[str, bool]]:
        self.fed += chunk
        return [(chunk, False)]

    def release(self) -> str:
        return ""

    def leftover(self) -> str:
        return ""


def test_what_is_left_goes_the_same_way_as_the_rest() -> None:
    link = RecordsWhatItIsFed()
    _finished, shown = run("import sys; sys.stdout.write('\\x1b[?1004hopen https://example.invalid/sign-in\\n')",
                           session_factory=EndedBeforeItIsAsked, sign_in_link=link)
    check("https://example.invalid/sign-in" in link.fed, f"the sign-in link watcher reads it too: {link.fed!r}")
    check("\x1b[?1004l" in shown.split("\x1b[?1004h", 1)[-1],
          f"and a mode it switched on as it left is switched off again: {shown!r}")


def test_all_of_it_is_shown_when_it_takes_more_than_one_read() -> None:
    finished, shown = run("for n in range(200): print(f'line {n:03d} ' + 'x' * 40)\nprint('the reason: no account')",
                          session_factory=EndedBeforeItIsAsked)
    check("line 000 " in shown and "line 199 " in shown and "the reason: no account" in shown,
          f"first line to last: {len(shown)} characters, ending {shown[-200:]!r}")


def test_what_it_prints_on_the_way_out_after_the_exit_input_is_shown() -> None:
    program = ("import sys, tty\n"
               "tty.setcbreak(0)\n"
               "sys.stdout.write('\\r\\n? for shortcuts\\r\\n'); sys.stdout.flush()\n"
               "sys.stdin.read(5)\n"
               "print('session saved, goodbye')\n")
    finished, shown = run(program, session_factory=EndsOnItsExitInput, complete_once_shown="? for shortcuts")
    check("? for shortcuts" in shown, f"the case reached the ordinary prompt: {shown!r}")
    check("session saved, goodbye" in shown, f"and what it said as it left is shown: {shown!r}")
    check(finished is True, f"the step is finished: {finished}")


class SpeaksDuringAPause:
    """The real session, and the loop's `sleep`: during the numbered pause the program is let go, and has ended."""

    def __init__(self, pause: int, then=None) -> None:
        self.pause, self.then, self.pauses = pause, then, 0

    def factory(self, args, **kwargs):
        self.session = provider_session.PtyForegroundSession(args, **kwargs)
        return self.session

    def sleep(self, _seconds: float) -> None:
        self.pauses += 1
        if self.pauses != self.pause:
            return
        self.session.write("go\r")
        self.session.wait(timeout=60)
        if self.then is not None:
            raise self.then


#: Records its setup, and says so only as it ends: a login command.
LOGIN = ("import sys\n"
         "print('? for shortcuts', flush=True)\n"
         "while sys.stdin.readline().strip() != 'go': pass\n"
         "print('signed in as somebody')\n")


def test_one_that_ends_in_the_pause_before_the_step_is_closed() -> None:
    for cli in ("claude", "codex"):  # one with an exit input to send, one without
        pause = SpeaksDuringAPause(1)
        finished, shown = run(LOGIN, cli=cli, session_factory=pause.factory, sleep=pause.sleep,
                              complete_once_shown="? for shortcuts")
        check(pause.pauses == 1, f"{cli}: it ended in the closing pause, and nothing was typed after: {pause.pauses}")
        check("signed in as somebody" in shown and finished, f"{cli}: what it said there is shown: {shown!r}")


def test_one_that_ends_during_the_last_wait_after_its_exit_input() -> None:
    pause = SpeaksDuringAPause(21)  # the closing pause, then the twenty waits after the exit input
    finished, shown = run(LOGIN, session_factory=pause.factory, sleep=pause.sleep,
                          complete_once_shown="? for shortcuts")
    check(pause.pauses == 21, f"it was still running until the last wait: {pause.pauses}")
    check("signed in as somebody" in shown and finished, f"what it said there is shown: {shown!r}")


#: Stays at its prompt, and says something when it is told to end.
SPEAKS_WHEN_ENDED = ("import signal, sys, time\n"
                     "def bye(*_):\n"
                     "    print('closing: not signed in', flush=True)\n"
                     "    sys.exit(1)\n"
                     "signal.signal(signal.SIGTERM, bye)\n"
                     # the ordinary prompt, the one screen a step with nothing recorded may be closed at
                     "print('\\u2500' * 40 + '\\n\\u276f \\n' + '\\u2500' * 40 + '\\n? for shortcuts', flush=True)\n"
                     "time.sleep(60)\n")


def test_what_one_says_as_switchyard_ends_it_is_shown() -> None:
    for way_out, watch, says in (
            ("recorded", {"complete_once_shown": "? for shortcuts"}, ""),
            ("quiet at its prompt", {"quiet_seconds": 0.1}, "still not recorded"),
            ("deadline", {"quiet_seconds": 3600.0, "timeout_seconds": 0.5}, "gave up waiting")):
        printed: list[str] = []
        started = time.monotonic()
        finished, shown = run(SPEAKS_WHEN_ENDED, cli="codex", session_factory=provider_session.PtyForegroundSession,
                              printed=printed, **watch)
        check(time.monotonic() - started < 30, f"{way_out}: Switchyard ended it; it did not end itself")
        check(finished is (way_out == "recorded") and says in " ".join(printed),
              f"{way_out}: the step left the loop that way: {finished}, {printed}")
        check("closing: not signed in" in shown, f"{way_out}: what it said then is shown: {shown!r}")


class SplitLineBreaks(provider_session.PtyForegroundSession):
    """The real session, delivering each line break in its own read (SYRD-1251)."""

    def __init__(self, args, **kwargs) -> None:
        super().__init__(args, **kwargs)
        self._pending: list[str] = []

    def wait_for_activity(self, timeout: float, input_fd: int | None = None) -> None:
        if self._pending:
            return
        super().wait_for_activity(timeout, input_fd)

    def read(self) -> str:
        if not self._pending:
            chunk = super().read()
            if chunk:
                self._pending = [part for part in re.split(r"(\r\n|\r|\n)", chunk) if part]
        return self._pending.pop(0) if self._pending else ""


def test_a_line_break_in_its_own_read_does_not_glue_prompt_lines_together() -> None:
    """SYRD-1251: a read containing only a line break must not be dropped from `recent`, or the prompt lines run
    together and stop reading as an ordinary prompt."""
    for way_out, watch, says in (
            ("quiet at its prompt", {"quiet_seconds": 0.1}, "still not recorded"),
            ("deadline", {"quiet_seconds": 3600.0, "timeout_seconds": 0.5}, "gave up waiting")):
        printed: list[str] = []
        started = time.monotonic()
        finished, shown = run(SPEAKS_WHEN_ENDED, cli="codex", session_factory=SplitLineBreaks,
                              printed=printed, **watch)
        check(time.monotonic() - started < 30, f"split {way_out}: Switchyard ended it; it did not end itself")
        check(finished is False and says in " ".join(printed),
              f"split {way_out}: the step left the loop that way: {finished}, {printed}")
        check("closing: not signed in" in shown, f"split {way_out}: what it said then is shown: {shown!r}")


def test_after_ctrl_c_nothing_more_is_said_about_the_step() -> None:
    pause = SpeaksDuringAPause(1, then=KeyboardInterrupt())
    shown: list[str] = []
    try:
        run(LOGIN, cli="codex", session_factory=pause.factory, sleep=pause.sleep,
            complete_once_shown="? for shortcuts", shown=shown)
    except KeyboardInterrupt:
        pass
    else:
        check(False, "Ctrl-C ends the run")
    check("? for shortcuts" in "".join(shown) and "signed in as somebody" not in "".join(shown),
          f"what was unread when the run was stopped is not shown: {shown!r}")


class NeverRunsOut:
    """Ended, with something it started still holding its terminal and printing."""

    reads = 0

    def __init__(self, args, **kwargs) -> None:
        return None

    def poll(self) -> int:
        return 0

    def read(self) -> str:
        self.reads += 1
        check(self.reads <= 1000, "the read of an ended provider's output is bounded")
        return "still printing\r\n"

    def close(self) -> None:
        return None


def test_something_that_keeps_printing_does_not_hold_the_step_open() -> None:
    finished, shown = run("", session_factory=NeverRunsOut)
    check("still printing" in shown and finished is False, f"some of it is shown and the step returns: {finished}")


def main() -> int:
    for name, value in list(globals().items()):
        if name.startswith("test_"):
            value()
    print(f"provider_session_last_output_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
