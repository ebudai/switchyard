#!/usr/bin/env python3
"""SYRD-1318: between two turns a `claude-sdk` pane does not read as idle while a prompt still waits in it.

A turn that ended wrote the idle record, and only then did the pane take the next line. With the real SDK (the pane of
`claude_sdk_real_package_test`) the gap is held open in the pane's own process, between the two:

* `switchyard restart-role` is refused there (a restart would end the prompt with the pane), and the prompt is answered
  once;
* a stop pause with one and with two waiting prompts is settled once, when the last is done, and not in the gap;
* a pause set in the gap stops the prompt that waits, as one sent before it;
* a `/clear` between the two leaves the pane busy too;
* so does a prompt that waits for the stop of a turn Claude Code began itself, until Ctrl-C drops it;
* a turn that failed leaves its failure on the record, and the pane busy;
* with nothing waiting, or only a command that starts no turn, the turn ends in idle as before.

Without the package: the turn's end is told once nothing waits any more, also when what waited was dropped.

Needs the package where a host has it (docs/anthropic-api-credits.md), or `SWITCHYARD_CLAUDE_SDK_PYTHON`.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import sys
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT / "scripts"), str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import claude_sdk_pane  # noqa: E402
import claude_sdk_real_package_test as real  # noqa: E402


def pane_process(tasks: Path, heard: Path) -> int:
    """The real pane, which waits before it takes a waiting line that the file `hold` names: one behind a turn, or one
    that a stop held back."""
    hold = tasks.with_name("hold")
    lines_class = claude_sdk_pane._prompt_input.PromptInput
    read = lines_class.readline

    def named(line: str) -> bool:
        with suppress(FileNotFoundError):
            return line.strip() in hold.read_text(encoding="utf-8").split()
        return False

    async def held(lines: Any) -> str:
        while lines._lines and named(lines._lines[0]):
            await asyncio.sleep(0.05)
        return await read(lines)

    stop_class = claude_sdk_pane._stop.TurnStop
    over = stop_class.over

    async def held_over(stop: Any) -> bool:
        line = getattr(stop.pane, "_next_line", "")  # a pane without the fix holds none: its failure is a check
        kept = await over(stop)
        while line and named(line):
            await asyncio.sleep(0.05)
        return kept

    lines_class.readline = held  # type: ignore[method-assign]
    stop_class.over = held_over  # type: ignore[method-assign]
    return real.pane_process(tasks, heard)


if __name__ == "__main__" and sys.argv[1:2] == ["--pane"]:  # under the SDK's interpreter, which has no psycopg
    raise SystemExit(pane_process(Path(sys.argv[2]), Path(sys.argv[3])))

import psycopg  # noqa: E402

import draft_splice_test  # noqa: E402,F401
import fixture_processes  # noqa: E402
import ticket_board_write_api_test as fixture  # noqa: E402
from assigned_implementation_queue_test import build_board, workflow  # noqa: E402
from claude_sdk_real_package_test import TARGET, check, until  # noqa: E402
from claude_sdk_real_stop_test import BANNER, commands, woken  # noqa: E402
from restart_busy import why_busy  # noqa: E402
from scripts.ticket_board import notify_listener as nl  # noqa: E402
from scripts.ticket_board import work_pause  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from tmux_socket_cleanup import run_isolated_tmux  # noqa: E402



def gate_for(rig: SimpleNamespace) -> Any:
    def tmux(argv: list[str], **_kwargs: Any) -> Any:
        return run_isolated_tmux(rig.pane.server, list(argv[1:]), check=True, text=True, capture_output=True, timeout=5.0)

    gate = nl.PaneActivityGate(
        state_store=nl.PaneHookStateStore(rig.scratch / "state"), role_runtimes={"main": "claude-sdk"},
        client_activity_runner=tmux, cursor_position_runner=tmux, capture_pane_runner=tmux, pane_pid_runner=tmux)
    gate.role_targets = {"main": TARGET}
    return gate


class Gap:
    """A turn that runs, lines that wait behind it, and the gap after it, held before the line `held` is taken."""

    def __init__(self, rig: SimpleNamespace) -> None:
        self.rig, self.api, self.file = rig, rig.api, rig.scratch / "hold"
        self.gate = gate_for(rig)

    def turn_with(self, *lines: str, held: str) -> None:
        self.rig.pane.tmux("send-keys", "-t", self.rig.pane.pane, "-R")
        self.api.hanging.clear()
        self.api.release.clear()
        self.api.asked.clear()
        self.file.write_text(held, encoding="utf-8")
        self.rig.send("PAID-THEN-HANG")
        until(self.api.hanging.is_set, lambda: f"a turn runs: {self.rig.pane.screen()!r}")
        for line in lines:
            self.rig.send(line)
        until(lambda: f"queued: {lines[-1]}" in self.rig.pane.screen(),
              lambda: f"{lines} wait: {self.rig.pane.screen()!r}")

    def opened(self) -> dict[str, Any]:
        """The record, once the pane has said what it says at the end of the turn."""
        rig = self.rig
        until(lambda: rig.record().get("source") not in ("claude-sdk.UserPromptSubmit", "claude-sdk.kept.UserPromptSubmit"),
              lambda: f"the turn ended: {rig.record()} {rig.pane.screen()!r}")
        time.sleep(0.3)
        return rig.record()

    def busy(self, what: str) -> None:
        """The pane reads as working, to the record and to `restart-role`."""
        record = self.rig.record()
        check(record.get("state") == "busy", f"{what}: a prompt waits, and the record says busy: {record}")
        refused = why_busy(self.gate, TARGET)
        check(refused, f"{what}: a restart is refused while a prompt waits: {refused!r} {record}")

    def close(self) -> None:
        self.file.unlink(missing_ok=True)

    def answered(self, *names: str) -> None:
        rig = self.rig
        until(lambda: f"REPLY-TO-{names[-1]}" in rig.pane.screen() and rig.record().get("state") == "idle",
              lambda: f"{names} answered: {rig.record()} {rig.pane.screen()!r}", wait=30)
        seen = [name for said in self.api.asked for name in names if f'"{name}"' in said]
        check(seen == list(names), f"each once, in order: {names} {seen}")
        until(lambda: why_busy(self.gate, TARGET) == "",
              lambda: f"then the pane may be restarted: {why_busy(self.gate, TARGET)!r}", wait=10)


def background() -> None:
    """A prompt typed while Ctrl-C ends a turn Claude Code began itself waits for that stop."""
    with real.real_pane(__file__) as rig:
        gap = Gap(rig)
        keys = lambda *given: rig.pane.tmux("send-keys", "-t", rig.pane.pane, *given)

        def stop_it(name: str, line: str) -> None:
            commands(rig, name)
            rig.api.hold.clear()
            woken(rig, name)
            keys("C-c")
            time.sleep(0.15)
            rig.send(line)

        gap.file.write_text("AFTER-STOPPED", encoding="utf-8")
        stop_it("one", "AFTER-STOPPED")
        until(lambda: BANNER in rig.pane.screen(), lambda: f"the stop ends: {rig.pane.screen()!r}", wait=20)
        time.sleep(0.5)
        gap.busy("behind a stop")
        gap.close()
        rig.api.hold.set()
        until(lambda: "REPLY-TO-AFTER-STOPPED" in rig.pane.screen() and rig.record().get("state") == "idle",
              lambda: f"then it runs: {rig.record()} {rig.pane.screen()!r}", wait=20)

        # Ctrl-C again drops it: nothing waits, and the stop ends in idle.
        keys("-R")
        rig.pane.tmux("clear-history", "-t", rig.pane.pane)
        stop_it("two", "AFTER-DROPPED")
        time.sleep(0.15)
        keys("C-c")
        until(lambda: BANNER in rig.pane.screen() and rig.record().get("state") == "idle",
              lambda: f"dropped, and idle: {rig.record()} {rig.pane.screen()!r}", wait=20)
        check(rig.record().get("source") == "claude-sdk.Stop" and why_busy(gap.gate, TARGET) == "",
              f"the turn's end, not a held one: {rig.record()}")
        rig.api.hold.set()


def restart() -> None:
    with real.real_pane(__file__) as rig:
        gap = Gap(rig)
        rig.ask("HELLO", "REPLY")
        check(rig.record().get("source") == "claude-sdk.Stop" and why_busy(gap.gate, TARGET) == "",
              f"nothing waiting: the turn ends in idle as before: {rig.record()}")

        gap.turn_with("AFTER-GAP", held="AFTER-GAP")
        gap.api.release.set()
        record = gap.opened()
        gap.busy("between two turns")
        check(record.get("provider_error") is None, f"and it is no failure: {record}")
        gap.close()
        gap.answered("AFTER-GAP")

        # A command starts no turn: the turn before it ends in idle.
        gap.turn_with("/status", held="/status")
        gap.api.release.set()
        record = gap.opened()
        check(record.get("state") == "idle" and record.get("source") == "claude-sdk.Stop",
              f"only a command waits: {record}")
        gap.close()
        until(lambda: "auth=api_key cwd=" in rig.pane.screen(), lambda: f"/status ran: {rig.pane.screen()!r}")

        # Behind a command, a prompt still waits.
        gap.turn_with("/usage", "AFTER-USAGE", held="AFTER-USAGE")
        gap.api.release.set()
        gap.opened()
        gap.busy("behind /usage")
        gap.close()
        gap.answered("AFTER-USAGE")

        # `/clear` says the session started, with the prompt after it still to run.
        gap.turn_with("/clear", "AFTER-CLEAR", held="AFTER-CLEAR")
        gap.api.release.set()
        until(lambda: rig.record().get("source") == "claude-sdk.SessionStart",
              lambda: f"/clear ran: {rig.record()} {rig.pane.screen()!r}")
        time.sleep(0.3)
        gap.busy("after /clear")
        check(rig.record().get("last_session_start", {}).get("source") == "clear",
              f"the board hears of the new session as before: {rig.record()}")
        gap.close()
        gap.answered("AFTER-CLEAR")

        # A turn that fails keeps its failure on the record, and the prompt behind it still waits.
        gap.file.write_text("AFTER-FAIL", encoding="utf-8")
        gap.api.asked.clear()
        # Both at once: the second is in the pane before the first turn starts, however soon that one fails.
        rig.pane.tmux("send-keys", "-t", rig.pane.pane, "TELL-THEN-FAIL", "Enter", "AFTER-FAIL", "Enter")
        until(lambda: rig.record().get("provider_error"),
              lambda: f"the turn fails: {rig.record()} {rig.pane.screen()!r}")
        time.sleep(0.3)
        record = rig.record()
        gap.busy("after a failed turn")
        check((record.get("provider_error") or {}).get("source") == "claude-sdk.StopFailure",
              f"the failure is on the record: {record}")
        # A stop pause leaves such a record alone by its source, and judges no screen between the two turns.
        check(record.get("source") == "claude-sdk.Waiting", f"and it says a prompt waits: {record}")
        gap.close()
        gap.answered("AFTER-FAIL")


def pause() -> None:
    with real.real_pane(__file__) as rig, temporary_cluster(prefix="s1318", shutdown="immediate") as cluster:
        gap = Gap(rig)
        api = rig.api
        admin = build_board(fixture, cluster, ROOT, "board")
        app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
            database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE))
        document = workflow(ROOT)
        for role in document["roles"]:
            if role["name"] == "main":
                role["runtime"] = "claude-sdk"
        app.apply_workflow(document, expected_revision=0, dry_run=False, caller_role="director")

        listener = SimpleNamespace(activity_gate=gap.gate.is_busy, logger=logging.getLogger("s1318"),
                                   activity_hold=SimpleNamespace(_terminal_states=lambda: ["done"]),
                                   sender=lambda _target, _message: None)
        director = psycopg.connect(admin, autocommit=True)
        director.execute("SET ROLE ticket_board_service")
        director.execute("SELECT set_config('ticket_board.caller_role', 'director', false)")
        conn = psycopg.connect(fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener"),
                               autocommit=True)
        interrupts = 0

        def stop(why: str) -> None:
            nonlocal interrupts
            interrupts = 0
            director.execute("SELECT ticket_board.pause_work('stop', %s)", (why,))

        def main_row() -> dict[str, Any]:
            status = json.loads(conn.execute("SELECT ticket_board.work_pause_status()::text").fetchone()[0])
            return next((r for r in status["pause"].get("roles") or [] if r["role"] == "main"), {})

        def run() -> None:
            nonlocal interrupts
            interrupts += work_pause.run(listener, conn)

        def not_settled(what: str) -> None:
            """Passes made while the gap is held neither settle the role nor take the pane for idle."""
            for _ in range(3):
                run()
                time.sleep(0.2)
                check(main_row().get("settled") is None and rig.record().get("state") == "busy",
                      f"{what}: not settled while a prompt waits: {main_row()} {rig.record()}")

        def settles(what: str, times: int, *names: str) -> None:
            """The passes go on until the role is settled; by then every prompt is over, and it stays so."""
            def over() -> bool:
                run()
                return main_row().get("settled") == "idle"
            until(over, lambda: f"{what}: settled: {main_row()} {rig.record()} {rig.pane.screen()!r}", wait=30)
            check(interrupts == times, f"{what}: interrupted {interrupts} times, not {times}")
            for _ in range(5):
                time.sleep(0.3)
                run()
                check(interrupts == times and rig.record().get("state") == "idle" and not gap.gate.is_busy(TARGET),
                      f"{what}: it stays idle: {interrupts} {rig.record()} {rig.pane.screen()!r}")
            director.execute("SELECT ticket_board.resume_work('done')")
            api.release.set()
            api.pause = 0.0
            rig.ask(f"AFTER-{what}", f"REPLY-TO-AFTER-{what}")
            for name in names:  # a stopped prompt stays in the conversation
                check(name in api.asked[-1], f"{what}: {name} is in the next conversation: {api.asked[-1]}")

        # One prompt waits behind the turn the pause interrupts; passes run in the gap.
        gap.turn_with("AFTER-FIRSTWAIT", held="AFTER-FIRSTWAIT")
        api.pause = 8.0
        stop("one prompt waits")
        run()
        check(interrupts == 1, f"the running turn is interrupted: {interrupts}")
        gap.opened()
        not_settled("one waiting prompt")
        gap.close()
        settles("ONE", 2, "AFTER-FIRSTWAIT")

        # Two wait: the gap is held between the first's turn and the second's.
        gap.turn_with("AFTER-PAIRA", "AFTER-PAIRB", held="AFTER-PAIRB")
        api.pause = 8.0
        stop("two prompts wait")

        def second_gap() -> bool:
            run()
            return interrupts >= 2 and rig.record().get("source") == "claude-sdk.Waiting"
        until(second_gap, lambda: f"the second gap: {interrupts} {rig.record()} {rig.pane.screen()!r}", wait=30)
        not_settled("between the two waiting prompts")
        gap.close()
        settles("TWO", 3, "AFTER-PAIRA", "AFTER-PAIRB")

        # The pause is set in the gap: what waits was sent before it, and is stopped too, each prompt once.
        gap.turn_with("AFTER-LATE", "AFTER-LATER", held="AFTER-LATE")
        api.release.set()
        gap.opened()
        gap.busy("before the pause")
        api.asked.clear()
        api.pause = 8.0
        stop("set between two turns")
        run()
        check(interrupts == 1 and main_row().get("settled") is None, f"the pause takes it: {interrupts} {main_row()}")
        not_settled("a pause set in the gap")
        gap.close()
        settles("GAPPAUSE", 2, "AFTER-LATE", "AFTER-LATER")
        # `/clear` waits behind the turn the pause interrupts, and a prompt behind that.
        gap.turn_with("/clear", "AFTER-WIPED", held="AFTER-WIPED")
        api.pause = 8.0
        stop("a clear and a prompt wait")
        run()
        until(lambda: rig.record().get("source") == "claude-sdk.SessionStart",
              lambda: f"/clear ran: {rig.record()} {rig.pane.screen()!r}")
        not_settled("between /clear and the prompt")
        gap.close()
        # After `/clear` the prompt goes to a new Claude Code, and a Ctrl-C before that one is connected loses it
        # (SYRD-1319, not this test's subject): no pass runs until the prompt is at the API.
        until(lambda: any("AFTER-WIPED" in said for said in api.asked),
              lambda: f"the prompt after /clear is sent: {rig.record()} {rig.pane.screen()!r}", wait=30)
        settles("CLEARED", 2, "AFTER-WIPED")
        director.close()
        conn.close()


class Recorded:
    """The pane's hooks, as a list; `on` is told each."""

    def __init__(self) -> None:
        self.said: list[tuple[str, str]] = []
        self.on: Any = None

    def emit(self, state: str, source: str, payload: dict[str, Any], **_kw: Any) -> None:
        self.said.append((state, source))
        if self.on is not None:
            self.on(state, source)


class Backend:
    """Answers at once, after `during`."""

    def __init__(self) -> None:
        self.during: Any = None

    async def run_turn(self, prompt: str, **_kw: Any) -> Any:
        if self.during is not None:
            during, self.during = self.during, None
            during()
        return claude_sdk_pane.TurnResult(ok=True, text=f"to {prompt}", transcript_written=True)

    async def reset(self, **_kw: Any) -> None: ...
    async def close(self) -> None: ...


@contextmanager
def bare_pane() -> Iterator[tuple[Any, Recorded, Backend]]:
    with tempfile.TemporaryDirectory(prefix="s1318b.") as raw:
        hooks, backend = Recorded(), Backend()
        pane = claude_sdk_pane.ClaudeSdkPane(
            model="m", effort="", cwd=raw, yolo=True, resume="", backend=backend, hooks=hooks,
            environ={"HOME": raw, "ANTHROPIC_API_KEY": "sk-ant-api03-FAKE"}, out=io.StringIO(), err=io.StringIO())
        yield pane, hooks, backend


STOP, WAITING = ("idle", "claude-sdk.Stop"), ("busy", "claude-sdk.Waiting")


def told_once_nothing_waits() -> None:
    """No terminal and no package: lines are put where the pane holds them."""
    def run(during: str, on_waiting: Any = None) -> list[tuple[str, str]]:
        with bare_pane() as (pane, hooks, backend):
            source = io.StringIO("one\n")
            backend.during = lambda: pane._lines._take(during.encode())
            if on_waiting is not None:
                hooks.on = lambda state, named: (state, named) == WAITING and on_waiting(pane)
            asyncio.run(pane.run_repl(source))
            return [said for said in hooks.said if not said[1].endswith("SessionStart")]

    prompt_start = ("busy", "claude-sdk.UserPromptSubmit")
    check(run("") == [prompt_start, STOP], f"nothing waits: {run('')}")
    check(run("two\r") == [prompt_start, WAITING, prompt_start, STOP], f"one prompt waits: {run('two' + chr(13))}")
    check(run("two\rthree\r") == [prompt_start, WAITING, prompt_start, WAITING, prompt_start, STOP], "two wait")
    for command in ("/status", "/usage", "  "):
        check(run(f"{command}\r") == [prompt_start, STOP], f"{command!r} starts no turn")
    check(run("/quit\rtwo\r") == [prompt_start, STOP], "what waits behind /quit never runs")
    # What the turn's end was waiting for is dropped before it runs: the end is told then, and once.
    dropped = run("two\r", lambda pane: pane._lines._lines.clear())
    check(dropped == [prompt_start, WAITING, STOP], f"dropped: {dropped}")
    left = run("two\r", lambda pane: (pane._lines._lines.clear(), pane._lines._lines.append("/status\n")))
    check(left == [prompt_start, WAITING, STOP], f"only a command is left: {left}")


def told_for_a_background_turn() -> None:
    """The end of a turn Claude Code began itself goes by the same rule as a prompt's."""
    def ends(typed: str) -> tuple[str, str]:
        with bare_pane() as (pane, hooks, _backend):
            pane._lines = claude_sdk_pane._prompt_input.PromptInput(io.StringIO(), pane.out)
            pane._handle_unsolicited_turn("start", None)
            pane._lines._take(typed.encode())
            pane._handle_unsolicited_turn("end", claude_sdk_pane.TurnResult(ok=True, text="bg"))
            return hooks.said[-1]

    check(ends("") == STOP, f"nothing waits behind a background turn: {ends('')}")
    check(ends("two\r") == WAITING, f"a prompt waits behind a background turn: {ends('two' + chr(13))}")


def stopped_once() -> None:
    """A Ctrl-C between two turns takes the next line: its turn is not one a stop pause need end again, which would
    be a second Ctrl-C, and drop what waits behind it. The line behind it is."""
    with bare_pane() as (pane, hooks, backend):
        def between() -> None:
            pane._lines._take(b"two\rthree\r")

        def ctrl_c() -> None:  # as the pane takes one read between two turns, where nothing runs
            hooks.on = None
            pane._lines.discard(waiting=False)
            pane._lines.interrupt_pending()

        backend.during = between
        hooks.on = lambda state, named: (state, named) == WAITING and ctrl_c()
        asyncio.run(pane.run_repl(io.StringIO("one\n")))
        starts = [named for state, named in hooks.said if named.endswith("UserPromptSubmit")]
        check(starts == ["claude-sdk.UserPromptSubmit"] * 2 + ["claude-sdk.kept.UserPromptSubmit"], f"{starts}")


def main() -> int:
    told_once_nothing_waits()
    print("ok told_once_nothing_waits")
    told_for_a_background_turn()
    print("ok told_for_a_background_turn")
    stopped_once()
    print("ok stopped_once")
    if not real.installed():
        return 1
    for scenario in (restart, background, pause):
        scenario()
        print("ok", scenario.__name__)
    print(f"OK: {real.CHECKS} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
