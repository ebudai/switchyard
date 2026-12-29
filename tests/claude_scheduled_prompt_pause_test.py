#!/usr/bin/env python3
"""SYRD-1193: a stop or a drain ends the turn a role's own scheduled prompt begins.

A role can schedule a prompt for itself (`CronCreate`, `ScheduleWakeup`, `/loop`). When it fires, Claude Code runs
`UserPromptSubmit` as for a typed one: only its transcript marks the turn (`turnOrigin: "scheduled"`), written after
the hook. A stop left such a turn running, and a drain never looked at it.

Claude Code itself (and the `claude-sdk` pane on the real SDK) in a private tmux pane, the installed pane hooks, a
loopback Messages API, a real board, and the listener's own `work_pause.run` and `PaneActivityGate`. The stand-in has
the role schedule a prompt for every minute, so this takes a few minutes of waiting for it.

* a scheduled turn running before the drain finishes, also with a prompt typed behind it during the drain;
* one that begins during a drain is interrupted once, and the role ends idle, typed nothing;
* a typed turn during the drain is left alone;
* one that begins during a stop is interrupted once, also with a prompt typed behind it, which then runs; so does
  one typed just as the interrupt goes out;
* a scheduled command (`/look`, `/loop ...`) Claude Code puts back in the composer is cleared, in a drain and in a
  stop, and a notice reaches the role after the resume; a person's own text there is left;
* `claude-sdk`: during a drain the news of a background command is left alone, the scheduled turn is not.

Needs Claude Code where a host installs it, or `SWITCHYARD_CLAUDE_CLI`, and the Agent SDK of
`claude_sdk_real_package_test`. It reaches nothing but the loopback API.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT / "scripts"), str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import psycopg  # noqa: E402

import claude_real_cli_stop_test as cli  # noqa: E402
import claude_sdk_real_package_test as real  # noqa: E402
import ticket_board_write_api_test as fixture  # noqa: E402
from assigned_implementation_queue_test import build_board, workflow  # noqa: E402
from claude_sdk_real_package_test import TARGET, check, until  # noqa: E402
from scripts.ticket_board import delivery_proof  # noqa: E402
from scripts.ticket_board import notify_listener as nl  # noqa: E402
from scripts.ticket_board import work_pause  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from tmux_socket_cleanup import run_isolated_tmux  # noqa: E402
import fixture_processes  # noqa: E402

#: The next fire of an every-minute prompt, and the few seconds Claude Code may put it off. A `ScheduleWakeup` of 60 s
#: is rounded up to a minute's start, so it can be nearly two.
NEXT_FIRE = 150.0


def latest_prompt(messages: list[dict[str, Any]]) -> str:
    """Which of this test's prompts the request's newest message asks last: Claude Code puts an interrupted turn's
    prompt into the same message as the one after it."""
    newest = json.dumps(messages[-1:])
    found = max(("SCHEDULE-EVERY-MINUTE", "LOOK-AT-THE-BUILD", "TYPED-BEHIND", "PAID-THEN-HANG", "NOTICE-"),
                key=newest.rfind)
    return found if found in newest else ""


class Api(cli.Api):
    """`SCHEDULE-EVERY-MINUTE` has the role schedule one; its turn, and `TYPED-BEHIND`, answer when the test says."""

    def __init__(self, *args: Any) -> None:
        self.fired, self.behind, self.fires = threading.Event(), threading.Event(), 0
        super().__init__(*args)

    def reply(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        last = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=-1)
        said, called = json.dumps(messages[last + 1:]), json.dumps(messages[last]) if last >= 0 else ""
        newest = latest_prompt(messages)

        def text(words: str) -> list[dict[str, Any]]:
            self.calls += 1
            return [{"type": "text", "text": words}]

        if "tool_result" in said and "CronCreate" in called:
            return text("SCHEDULED")
        if "SCHEDULE-EVERY-MINUTE" in said and "tool_result" not in said:
            self.calls += 1
            return [{"type": "tool_use", "id": f"toolu_{self.calls}", "name": "CronCreate",
                     "input": {"cron": "* * * * *", "prompt": "LOOK-AT-THE-BUILD", "recurring": True}}]
        if newest == "TYPED-BEHIND":
            self.behind.wait(120)
            return text("BEHIND-ANSWERED")
        if newest == "LOOK-AT-THE-BUILD":
            self.fires += 1
            self.fired.wait(120)
            return text("LOOKED")
        return super().reply(messages)


@contextmanager
def board(prefix: str, server: str, state_dir: Path, runtime: str) -> Iterator[SimpleNamespace]:
    """A real board with `main` on `runtime`, and the listener's pause pass over the pane in the tmux `server`."""
    with temporary_cluster(prefix=prefix, shutdown="immediate") as cluster:
        admin = build_board(fixture, cluster, ROOT, "board")
        app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
            database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE))
        document = workflow(ROOT)
        for role in document["roles"]:
            if role["name"] == "main":
                role["runtime"] = runtime
        app.apply_workflow(document, expected_revision=0, dry_run=False, caller_role="director")

        def tmux(argv: list[str], **_kwargs: Any) -> Any:
            return run_isolated_tmux(server, list(argv[1:]), check=True, text=True, capture_output=True, timeout=5.0)

        gate = nl.PaneActivityGate(
            state_store=nl.PaneHookStateStore(state_dir), role_runtimes={"main": runtime},
            client_activity_runner=tmux, cursor_position_runner=tmux, capture_pane_runner=tmux, pane_pid_runner=tmux)
        gate.role_targets = {"main": TARGET}
        typed: list[str] = []
        listener = SimpleNamespace(activity_gate=gate.is_busy, logger=logging.getLogger(prefix),
                                   activity_hold=SimpleNamespace(_terminal_states=lambda: ["done"]),
                                   sender=lambda _target, message: typed.append(message))
        director = psycopg.connect(admin, autocommit=True)
        director.execute("SET ROLE ticket_board_service")
        director.execute("SELECT set_config('ticket_board.caller_role', 'director', false)")
        conn = psycopg.connect(fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener"),
                               autocommit=True)

        def row() -> dict[str, Any]:
            status = json.loads(conn.execute("SELECT ticket_board.work_pause_status()::text").fetchone()[0])
            return next((r for r in status["pause"].get("roles") or [] if r["role"] == "main"), {})

        def pause(mode: str) -> None:
            director.execute("SELECT ticket_board.pause_work(%s, 'measuring')", (mode,))

        def resume() -> None:
            director.execute("SELECT ticket_board.resume_work('done')")

        with director, conn:
            yield SimpleNamespace(gate=gate, listener=listener, conn=conn, row=row, pause=pause, resume=resume,
                                  typed=typed, run=lambda: work_pause.run(listener, conn))


def left_alone(b: SimpleNamespace, rig: SimpleNamespace, what: str) -> None:
    for _ in range(4):
        time.sleep(0.3)
        check(b.run() == 0 and rig.record().get("state") == "busy",
              f"{what} is left alone: {b.row()} {rig.record()} {rig.pane.screen()!r}")


def interrupts_it(b: SimpleNamespace, rig: SimpleNamespace, what: str) -> None:
    """A pass interrupts the turn: the next one, or one soon after, since Claude Code writes its mark a moment later."""
    until(lambda: b.run() == 1, lambda: f"{what} is interrupted: {b.row()} {rig.record()} {rig.pane.screen()!r}", wait=10)


def ends_once(b: SimpleNamespace, rig: SimpleNamespace, what: str) -> None:
    """The turn that is running now is interrupted once; the role is then idle, to the gate and on the board."""
    interrupts_it(b, rig, what)
    interrupts = 0

    def is_over() -> bool:
        nonlocal interrupts
        interrupts += b.run()
        return b.row().get("settled") == "idle" and rig.record().get("state") == "idle"

    until(is_over, lambda: f"{what}: it ends: {b.row()} {rig.record()} {rig.pane.screen()!r}", wait=30)
    for _ in range(4):
        time.sleep(0.3)
        interrupts += b.run()
    check(interrupts == 0 and rig.record().get("state") == "idle" and not b.gate.is_busy(TARGET),
          f"{what}: once, and it stays idle: {interrupts} {rig.record()} {rig.pane.screen()!r}")


def fires(rig: SimpleNamespace, what: str) -> None:
    """The scheduled prompt's next turn has called the API and waits for its reply."""
    before = rig.api.fires
    until(lambda: rig.api.fires > before and rig.record().get("state") == "busy",
          lambda: f"{what}: the scheduled prompt fires: {rig.record()} {rig.pane.screen()!r}", wait=NEXT_FIRE)


def plain() -> None:
    with cli.real_cli(Api) as rig, board("s1193", rig.pane.server, rig.scratch / "state", "claude") as b:
        api = rig.api
        interrupted = lambda: rig.pane.screen().count(cli.INTERRUPTED)  # noqa: E731

        def idle(what: str) -> None:
            until(lambda: what in rig.pane.screen() and rig.record().get("state") == "idle",
                  lambda: f"{what!r}, then idle: {rig.record()} {rig.pane.screen()!r}", wait=30)

        rig.answered("SCHEDULE-EVERY-MINUTE")

        fires(rig, "with no pause")
        named = rig.record().get("turn_prompt") or {}
        check(named.get("id") and rig.record().get("source") == "claude.UserPromptSubmit",
              f"it looks typed, and names its prompt: {rig.record()}")
        check(b.run() == 0, "no pause, nothing interrupted")
        began = rig.record()["turn_started_at"]
        b.pause("drain")
        left_alone(b, rig, "a scheduled turn running before the drain")
        rig.send("TYPED-BEHIND")  # during the drain: the hook runs under the running turn's id
        until(lambda: rig.record().get("turn_started_at") != began, lambda: f"the hook ran: {rig.record()}")
        check(rig.record().get("turn_prompt") == named, f"the same prompt: {rig.record()} {named}")
        left_alone(b, rig, "the same turn, with a prompt typed behind it")
        api.behind.set()
        api.fired.set()
        idle("BEHIND-ANSWERED")
        check(interrupted() == 0 and b.row() == {}, f"nothing was interrupted: {b.row()} {rig.pane.screen()!r}")
        api.fired.clear()
        api.behind.clear()

        fires(rig, "during the drain")
        ends_once(b, rig, "a scheduled turn that began during the drain")
        check(interrupted() == 1 and b.typed == [] and not b.row().get("noticed_at"),
              f"and nothing is typed into the pane: {b.typed} {b.row()}")

        api.hanging.clear()
        api.release.clear()
        rig.send("PAID-THEN-HANG")
        until(api.hanging.is_set, lambda: f"a typed turn runs: {rig.pane.screen()!r}")
        left_alone(b, rig, "a typed turn during the drain")
        api.release.set()
        idle("LATE")
        check(interrupted() == 1, f"it was not interrupted: {rig.pane.screen()!r}")
        b.resume()

        b.pause("stop")
        fires(rig, "during the stop")
        ends_once(b, rig, "a scheduled turn that began during the stop")
        check(interrupted() == 2, f"once: {rig.pane.screen()!r}")

        fires(rig, "again during the stop")
        began = rig.record()["turn_started_at"]
        rig.send("TYPED-BEHIND-TOO")  # before the listener's pass: the record now reads as a later, typed turn
        until(lambda: rig.record().get("turn_started_at") != began, lambda: f"the hook ran: {rig.record()}")
        interrupts_it(b, rig, "the scheduled turn a prompt was typed behind")
        until(lambda: interrupted() == 3, lambda: f"Esc ended it: {rig.pane.screen()!r}", wait=20)
        left_alone(b, rig, "the typed prompt's turn after it")
        api.behind.set()
        idle("BEHIND-ANSWERED")
        check(b.run() == 0 and interrupted() == 3, f"the typed one ran to its end: {b.row()} {rig.pane.screen()!r}")
        b.resume()

        api.behind.clear()
        fires(rig, "with no pause, before a stop")
        b.pause("stop")
        keys, answered = work_pause._keys, rig.pane.screen().count("BEHIND-ANSWERED")

        def typed_as_esc_goes(*given: Any, **named: Any) -> None:
            work_pause._keys = keys
            began = rig.record()["turn_started_at"]
            rig.send("TYPED-BEHIND-AS-IT-ENDS")
            until(lambda: rig.record().get("turn_started_at") != began, lambda: f"the hook ran: {rig.record()}")
            keys(*given, **named)

        work_pause._keys = typed_as_esc_goes
        try:
            interrupts_it(b, rig, "a scheduled turn running before the stop")
        finally:
            work_pause._keys = keys
        left_alone(b, rig, "a prompt typed as the interrupt went out")
        api.behind.set()
        until(lambda: rig.pane.screen().count("BEHIND-ANSWERED") > answered and rig.record().get("state") == "idle",
              lambda: f"it is answered: {rig.record()} {b.row()} {rig.pane.screen()!r}", wait=30)
        b.resume()
        api.fired.set()


def scheduling(tool: str, prompt: str) -> type[Api]:
    """A stand-in whose role schedules `prompt` with `tool`, and has the custom command `/look`."""

    class Scheduling(Api):
        def __init__(self, tasks: Path, files: Path) -> None:
            commands = files.parent / "home" / ".claude" / "commands"
            commands.mkdir(parents=True)
            (commands / "look.md").write_text("---\ndescription: look\n---\nLOOK-AT-THE-BUILD now\n", encoding="utf-8")
            super().__init__(tasks, files)

        def reply(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
            last = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=-1)
            if last >= 0 and "tool_result" in json.dumps(messages[last + 1:]) and tool in json.dumps(messages[last]):
                self.calls += 1
                return [{"type": "text", "text": "SCHEDULED"}]
            blocks = super().reply(messages)
            for block in blocks:
                if block.get("name") == "CronCreate":
                    block["name"] = tool
                    block["input"] = ({"cron": "* * * * *", "prompt": prompt, "recurring": True} if tool == "CronCreate"
                                      else {"delaySeconds": 60, "reason": "x", "noop": False, "prompt": prompt})
            return blocks

    return Scheduling


#: A long `/loop` of several lines, one quoted: the composer scrolls, and shows only its end.
LONG_LOOP = "/loop LOOK-AT-THE-BUILD\n> as it was quoted\n" + " ".join(f"word{n:04d}" for n in range(900))


def returned(mode: str, tool: str, prompt: str, name: str) -> None:
    """Claude Code puts an unanswered command back in the composer: cleared, and the role can be reached again."""
    with cli.real_cli(scheduling(tool, prompt)) as rig, \
            board(f"s1193{mode}", rig.pane.server, rig.scratch / "state", "claude") as b:
        composer = lambda: delivery_proof.read_composer(b.gate, TARGET)  # noqa: E731
        rig.answered("SCHEDULE-EVERY-MINUTE")
        b.pause(mode)
        fires(rig, f"{name} during the {mode}")
        ends_once(b, rig, f"{name} during the {mode}")
        check(composer() == "" and b.row().get("settled") == "idle",
              f"what {name} put back is cleared: {composer()!r} {b.row()} {rig.pane.screen()!r}")
        b.resume()
        for _ in range(4):
            time.sleep(0.3)
            check(not b.gate.is_busy(TARGET), f"after the resume the board can type: {b.gate.last_trace(TARGET)}")
        sent = rig.pane.send(target=TARGET, notice="NOTICE-1 is waiting")
        check(sent.returncode == 0, f"a notice is typed: {sent.returncode} {sent.stderr[-300:]}")
        until(lambda: "REPLY-TO-NOTICE-1" in rig.pane.screen() and rig.record().get("state") == "idle",
              lambda: f"and answered: {rig.record()} {rig.pane.screen()!r}", wait=30)
        if tool != "CronCreate":
            return
        rig.send("half typed by me")  # sends nothing: the Enter is taken back
        until(lambda: rig.record().get("state") == "idle", lambda: f"it ends: {rig.record()}", wait=30)
        rig.pane.tmux("send-keys", "-t", rig.pane.pane, "-l", "half typed by me")
        b.pause(mode)
        fires(rig, f"{name} with a person's text in the composer")
        interrupts_it(b, rig, f"{name} with a person's text in the composer")
        until(lambda: b.run() == 0 and b.row().get("settled"), lambda: f"it ends: {b.row()} {rig.pane.screen()!r}", wait=30)
        check(composer() == "half typed by me" and b.row()["settled"] == "prompt_returned",
              f"a person's own text is left alone: {composer()!r} {b.row()} {rig.pane.screen()!r}")
        b.resume()


def sdk() -> None:
    plain_reply = real.Api.reply

    def reply(self: real.Api, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        last = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=-1)
        said, called = json.dumps(messages[last + 1:]), json.dumps(messages[last]) if last >= 0 else ""
        if "tool_result" in said and "CronCreate" in called:
            self.calls += 1
            return [{"type": "text", "text": "SCHEDULED"}]
        if "SCHEDULE-EVERY-MINUTE" in said and "tool_result" not in said:
            self.calls += 1
            return [{"type": "tool_use", "id": f"toolu_{self.calls}", "name": "CronCreate",
                     "input": {"cron": "* * * * *", "prompt": "LOOK-AT-THE-BUILD", "recurring": True}}]
        if latest_prompt(messages) == "LOOK-AT-THE-BUILD":
            self.calls += 1
            self.fires = getattr(self, "fires", 0) + 1
            self.hanging.set()
            self.release.wait(120)
            return [{"type": "text", "text": "LOOKED"}]
        return plain_reply(self, messages)

    real.Api.reply = reply
    try:
        with real.real_pane() as rig, board("s1193s", rig.pane.server, rig.scratch / "state", "claude-sdk") as b:
            api = rig.api
            api.fires = 0
            rig.ask("RUN-TILL-one", "STARTED")
            b.pause("drain")

            api.hold.clear()  # the news' turn waits
            calls = api.woken
            (rig.files / "one").touch()
            until(lambda: api.woken > calls and rig.record().get("state") == "busy",
                  lambda: f"the command's news starts a turn: {rig.record()} {rig.pane.screen()!r}")
            left_alone(b, rig, "claude-sdk: a background command's news during the drain")
            api.hold.set()
            until(lambda: rig.record().get("state") == "idle", lambda: f"it ends: {rig.record()}")

            rig.ask("SCHEDULE-EVERY-MINUTE", "SCHEDULED")  # typed: nothing to end
            check(b.run() == 0 and b.row() == {}, f"nothing interrupted so far: {b.row()}")
            api.release.clear()
            fires(rig, "claude-sdk, during the drain")
            check((rig.record().get("turn_prompt") or {}).get("transcript"),
                  f"claude-sdk names its transcript: {rig.record()}")
            ends_once(b, rig, "claude-sdk: a scheduled turn that began during the drain")
            check(rig.pane.screen().count(work_pause.INTERRUPTED_WORDS["claude-sdk"]) == 1,
                  f"once: {rig.pane.screen()!r}")
            b.resume()
            api.release.set()
    finally:
        real.Api.reply = plain_reply


def main() -> int:
    if not os.access(cli.CLI, os.X_OK):
        print(f"cannot run: Claude Code is not installed ({cli.CLI})", file=sys.stderr)
        return 1
    if not real.installed():
        return 1
    plain()
    returned("drain", "CronCreate", "/look", "a scheduled command")
    returned("stop", "ScheduleWakeup", LONG_LOOP, "a long /loop")
    sdk()
    print(f"OK: {real.CHECKS} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
