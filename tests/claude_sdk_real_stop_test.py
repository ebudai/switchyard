#!/usr/bin/env python3
"""SYRD-1116: Ctrl-C and the board's stop pause end what a `claude-sdk` pane runs, with the real SDK.

The pane of `claude_sdk_real_package_test`: the pinned package and its Claude Code, a loopback Messages API, the real pane
hook. The pause is a real board's, carried out by the listener's own `work_pause.run` and `PaneActivityGate`.

Claude Code starts a turn by itself for each background command that finished, the next as soon as the one before ends:

* Ctrl-C with one such turn running and the news of a second command waiting ends idle, with one banner and no further
  call; the next prompt is answered, and its request carries both commands' news;
* a stop pause does the same. A command that finishes during the pause starts a turn, which is stopped too, and the board
  says idle again; a turn typed during the pause is left alone. The news of a command that finished during an answered
  turn starts nothing once the pause has stopped that turn. A prompt that waited behind the stopped turn is
  stopped too, and is in the conversation;
* a prompt sent at once after Ctrl-C is answered once, time after time, whenever Ctrl-C came in the turn before it; so
  are one that already waited in the pane, and one Claude Code already had behind its own turn (SYRD-1139);
* a Claude Code that does not answer the interrupt is replaced, and a prompt sent as soon as the record says idle is
  answered by the new one.

Needs the package where a host has it (docs/anthropic-api-credits.md), or `SWITCHYARD_CLAUDE_SDK_PYTHON`.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT / "scripts"), str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

# All of it here: the scenarios run in threads, which must not import the same modules at once.
import psycopg  # noqa: E402

import claude_sdk_real_package_test as real  # noqa: E402
import draft_splice_test  # noqa: E402,F401
import ticket_board_write_api_test as fixture  # noqa: E402
from assigned_implementation_queue_test import build_board, workflow  # noqa: E402
from claude_sdk_real_package_test import TARGET, check, until  # noqa: E402
from scripts.ticket_board import notify_listener as nl  # noqa: E402
from scripts.ticket_board import work_pause  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from tmux_socket_cleanup import run_isolated_tmux  # noqa: E402
import fixture_processes  # noqa: E402

BANNER = "Interrupted · ready for next prompt"
NEWS = "<task-notification>"


def commands(rig: SimpleNamespace, *names: str) -> None:
    """Start one background command for each name; it ends when a file of that name exists."""
    for name in names:
        rig.pane.tmux("send-keys", "-t", rig.pane.pane, "-R")  # an empty screen: "STARTED" is this one's
        rig.ask(f"RUN-TILL-{name}", "STARTED")


def finish(rig: SimpleNamespace, name: str) -> None:
    """The command ends, and Claude Code has said so."""
    before = rig.heard.read_text(encoding="utf-8").split().count("task_notification")
    (rig.files / name).touch()
    until(lambda: rig.heard.read_text(encoding="utf-8").split().count("task_notification") > before,
          lambda: f"Claude Code says {name} finished: {rig.heard.read_text(encoding='utf-8')}")


def woken(rig: SimpleNamespace, name: str) -> None:
    """The command ends, and the turn it starts has called the API and waits for its reply."""
    calls = rig.api.woken
    finish(rig, name)
    until(lambda: rig.api.woken > calls and rig.record().get("state") == "busy",
          lambda: f"{name} starts a turn: {rig.api.woken} {rig.record()}")


def ctrl_c() -> None:
    with real.real_pane() as rig:
        commands(rig, "one", "two")
        rig.api.hold.clear()
        woken(rig, "one")
        finish(rig, "two")
        calls = rig.api.woken
        rig.pane.tmux("send-keys", "-t", rig.pane.pane, "C-c")
        rig.settled(BANNER)
        time.sleep(1.5)  # a turn that the second command starts would show by now
        check(rig.record().get("state") == "idle" and rig.pane.screen().count(BANNER) == 1,
              f"Ctrl-C ends idle although a second command's news waited: {rig.record()} {rig.pane.screen()!r}")
        check(rig.api.woken <= calls + 1, f"and no turn went on: {rig.api.woken - calls} further calls")
        rig.api.hold.set()
        rig.ask("AFTER-STOP", "REPLY-TO-AFTER-STOP")
        check(rig.api.asked[-1].count(NEWS) == 2, f"the next prompt carries both commands' news: {rig.api.asked[-1]}")
        commands(rig, "three")
        (rig.files / "three").touch()
        rig.settled("[background] WOKEN")  # a later command wakes the role as before


def hung() -> None:
    with real.real_pane() as rig:
        commands(rig, "one")
        rig.api.hold.clear()
        woken(rig, "one")
        pane_pid = rig.pane.tmux("display-message", "-p", "-t", rig.pane.pane, "#{pane_pid}").stdout.strip()
        claude = [int(pid) for pid in subprocess.run(["pgrep", "-P", pane_pid], capture_output=True, text=True).stdout.split()]
        stopped = 0
        for pid in claude:
            with suppress(ProcessLookupError):  # the pane's hook for the turn's start may still be there, and then ends
                os.kill(pid, signal.SIGSTOP)
                stopped += 1
        check(stopped, "Claude Code runs under the pane")
        started = time.monotonic()
        rig.pane.tmux("send-keys", "-t", rig.pane.pane, "C-c")
        until(lambda: rig.record().get("state") == "idle", lambda: f"idle: {rig.record()}", wait=45)
        took = time.monotonic() - started
        rig.api.hold.set()
        rig.send("AFTER-HANG")  # not `settled`: the SDK's own warning about the old one leaves rows on the screen (SYRD-1134)
        until(lambda: "REPLY-TO-AFTER-HANG" in rig.pane.screen() and rig.record().get("state") == "idle",
              lambda: f"a prompt sent as soon as it says idle is answered: {rig.record()} {rig.pane.screen()!r}")
        check(len(rig.api.asked) == 1, f"once: {rig.api.asked}")
        check(took < 45, f"the SDK's own minute is not waited for: {took:.0f} s")


def prompts() -> None:
    """Every prompt here is a word of its own, which the API answers by name and notes."""
    letters = "ABCDEFGHIJKLMNOPQRSTUVWX"
    with real.real_pane() as rig:
        api, keys = rig.api, lambda *given: rig.pane.tmux("send-keys", "-t", rig.pane.pane, *given)
        rig.ask("HELLO", "REPLY")

        def answered(*names: str) -> None:
            until(lambda: f"REPLY-TO-{names[-1]}" in rig.pane.screen() and rig.record().get("state") == "idle",
                  lambda: f"{names} answered: {rig.record()} {rig.pane.screen()!r}", wait=30)
            seen = [name for said in api.asked for name in names if f'"{name}"' in said]
            check(seen == list(names), f"each once, in order: {names} {seen}")
            api.asked.clear()

        def hang(wait: float | None = None) -> None:
            """A turn that does not end by itself; `wait` seconds into it, or once it has called the API twice."""
            api.hanging.clear()
            api.release.clear()
            rig.send("PAID-THEN-HANG")
            if wait is None:
                until(api.hanging.is_set, lambda: f"the turn runs: {rig.pane.screen()!r}")
            else:
                time.sleep(wait)

        for number, letter in enumerate(letters):
            hang(None if number % 2 else number * 0.01)
            keys("C-c", f"AFTER-{letter}", "Enter")
            answered(f"AFTER-{letter}")
        for letter in letters[:6]:
            hang()
            for half in ("Y", "Z"):
                rig.send(f"AFTER-{letter}{half}")
            until(lambda: f"queued: AFTER-{letter}Z" in rig.pane.screen(), lambda: f"both wait: {rig.pane.screen()!r}")
            keys("C-c")
            answered(f"AFTER-{letter}Y", f"AFTER-{letter}Z")
        api.release.set()
        for letter in letters[:3]:
            commands(rig, letter)
            api.hold.clear()
            woken(rig, letter)
            api.pause = 1.5  # the reply takes longer than any wait that does not look at the turn
            rig.send(f"AFTER-{letter}{letter}")
            time.sleep(0.3)
            keys("C-c")
            answered(f"AFTER-{letter}{letter}")
            api.pause = 0.0
            api.hold.set()


def pause() -> None:
    with real.real_pane() as rig, temporary_cluster(prefix="s1116", shutdown="immediate") as cluster:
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

        def tmux(argv: list[str], **_kwargs: Any) -> Any:
            return run_isolated_tmux(rig.pane.server, list(argv[1:]), check=True, text=True, capture_output=True, timeout=5.0)

        gate = nl.PaneActivityGate(
            state_store=nl.PaneHookStateStore(rig.scratch / "state"), role_runtimes={"main": "claude-sdk"},
            client_activity_runner=tmux, cursor_position_runner=tmux, capture_pane_runner=tmux, pane_pid_runner=tmux)
        gate.role_targets = {"main": TARGET}
        listener = SimpleNamespace(activity_gate=gate.is_busy, logger=logging.getLogger("s1116"),
                                   activity_hold=SimpleNamespace(_terminal_states=lambda: ["done"]),
                                   sender=lambda _target, _message: None)
        director = psycopg.connect(admin, autocommit=True)
        director.execute("SET ROLE ticket_board_service")
        director.execute("SELECT set_config('ticket_board.caller_role', 'director', false)")
        conn = psycopg.connect(fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener"),
                               autocommit=True)

        def stopped(what: str, passes: int = 1) -> None:
            """The pass interrupts the turn, once; the role is then idle on its pane, to the gate and on the board."""
            check(gate.is_busy(TARGET), f"{what}: the gate says busy, so a restart is refused: {gate.last_trace(TARGET)}")
            calls, interrupts = api.woken, 0

            def is_over() -> bool:
                nonlocal interrupts
                interrupts += work_pause.run(listener, conn)
                status = json.loads(conn.execute("SELECT ticket_board.work_pause_status()::text").fetchone()[0])
                main = next((r for r in status["pause"].get("roles") or [] if r["role"] == "main"), {})
                return bool(main.get("interrupted_at")) and main.get("settled") == "idle"
            until(is_over, lambda: f"{what}: the board says idle: {rig.record()} {rig.pane.screen()!r}", wait=20)
            check(interrupts == passes, f"{what}: interrupted {interrupts} times")
            for _ in range(5):  # what a waiting command's turn would undo
                time.sleep(0.3)
                check(work_pause.run(listener, conn) == 0 and rig.record().get("state") == "idle"
                      and not gate.is_busy(TARGET), f"{what}: it stays idle: {rig.record()} {rig.pane.screen()!r}")
            check(api.woken <= calls + 1, f"{what}: no turn goes on: {api.woken - calls} further calls")

        commands(rig, "one", "two", "three")
        api.hold.clear()
        woken(rig, "one")
        finish(rig, "two")
        director.execute("SELECT ticket_board.pause_work('stop', 'a background turn runs')")
        stopped("a second command had finished before the pause")
        woken(rig, "three")
        stopped("a third finishes during it")

        api.hanging.clear()
        api.release.clear()
        rig.send("PAID-THEN-HANG")
        until(api.hanging.is_set, lambda: f"a typed turn runs: {rig.pane.screen()!r}")
        for _ in range(3):
            check(work_pause.run(listener, conn) == 0 and rig.record().get("state") == "busy",
                  f"a turn typed during the pause is left alone: {rig.record()}")
        api.release.set()
        rig.settled("LATE")
        director.execute("SELECT ticket_board.resume_work('done')")

        api.hold.set()
        rig.ask("AFTER-PAUSE", "REPLY-TO-AFTER-PAUSE")
        commands(rig, "four")
        api.hold.clear()
        api.hanging.clear()
        api.release.clear()
        rig.send("PAID-THEN-HANG")
        until(api.hanging.is_set, lambda: f"an answered turn runs: {rig.pane.screen()!r}")
        finish(rig, "four")
        director.execute("SELECT ticket_board.pause_work('stop', 'an answered turn runs')")
        stopped("a command had finished during an answered turn")
        director.execute("SELECT ticket_board.resume_work('done')")

        api.hanging.clear()
        rig.send("PAID-THEN-HANG")
        until(api.hanging.is_set, lambda: f"an answered turn runs: {rig.pane.screen()!r}")
        api.asked.clear()
        api.pause = 8.0
        rig.send("AFTER-WAITING")
        until(lambda: "queued: AFTER-WAITING" in rig.pane.screen(), lambda: f"it waits: {rig.pane.screen()!r}")
        director.execute("SELECT ticket_board.pause_work('stop', 'a prompt waits')")
        stopped("a prompt waited behind the turn", passes=2)
        director.execute("SELECT ticket_board.resume_work('done')")
        api.pause = 0.0
        check(any("AFTER-WAITING" in said for said in api.asked), f"it had reached the API: {api.asked}")
        rig.ask("AFTER-WAITED", "REPLY-TO-AFTER-WAITED")
        check("AFTER-WAITING" in api.asked[-1], f"and it is in the conversation: {api.asked[-1]}")
        api.release.set()
        api.hold.set()
        rig.ask("AFTER-ALL", "REPLY-TO-AFTER-ALL")
        director.close()
        conn.close()


def main() -> int:
    if not real.installed():
        return 1
    with ThreadPoolExecutor() as pool:  # a pane each
        for scenario, done in [(s, pool.submit(s)) for s in (ctrl_c, hung, prompts, pause)]:
            done.result()
            print("ok", scenario.__name__)
    print(f"OK: {real.CHECKS} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
