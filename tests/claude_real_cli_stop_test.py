#!/usr/bin/env python3
"""SYRD-1169: the board's stop pause ends the turns the plain `claude` CLI begins by itself.

Measured on Claude Code 2.1.358, offline: when a background command, a background sub-agent or a Monitor ends, Claude
Code starts a turn by itself -- at once when the pane is idle, else as soon as the running turn ends, also one Esc ended.
It runs `UserPromptSubmit` with a `<task-notification>` prompt, so the pane's record read like a typed turn and a stop
pause left every such turn begun after it running.

The real CLI in a private tmux pane with the installed pane hooks, a loopback Messages API, a real board, and the
listener's own `work_pause.run` and `PaneActivityGate`:

* a command that ended before the stop: its running turn is interrupted, and so is the turn of a second command whose
  news waited behind it; the role is then idle on its pane, to the gate and on the board, and stays so;
* a command that ends during the stop: the turn it starts is interrupted;
* a command that ended while the running turn's own command ran (SYRD-1249): the stop's Esc leaves that turn's last
  records under the id of the turn that follows, which is interrupted all the same;
* a turn typed during the stop is left alone; the news of a command that ended during it is not;
* news that joins a typed turn instead -- handed over with a tool's result, under that turn's `prompt_id` or, for a
  prompt that waited behind an interrupted turn, under one no hook ever said -- leaves the turn typed.

Needs Claude Code where a host installs it, or `SWITCHYARD_CLAUDE_CLI`. It reaches nothing but the loopback API.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import sys
import tempfile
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

import claude_sdk_real_package_test as real  # noqa: E402
import ticket_board_write_api_test as fixture  # noqa: E402
from assigned_implementation_queue_test import build_board, workflow  # noqa: E402
from claude_sdk_real_package_test import TARGET, check, until  # noqa: E402
from draft_splice_test import Pane  # noqa: E402
from scripts.ticket_board import notify_listener as nl  # noqa: E402
from scripts.ticket_board import work_pause  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from tmux_socket_cleanup import run_isolated_tmux  # noqa: E402
import fixture_processes  # noqa: E402

CLI = os.environ.get("SWITCHYARD_CLAUDE_CLI") or "/opt/claude-code/bin/claude"
KEY = "sk-ant-api03-FAKE-syrd1169-loopback-only"
INTERRUPTED = work_pause.INTERRUPTED_WORDS["claude"]


class Api(real.Api):
    """`TOOLS-A` runs two commands in the turn's own time, `TOOLS-B` and `TOOLS-C` one; a file of the command's name
    ends each."""

    def reply(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        last = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=-1)
        said, called = json.dumps(messages[last + 1:]), json.dumps(messages[last]) if last >= 0 else ""

        def tool(name: str) -> list[dict[str, Any]]:
            wait = f"until [ -e {self.files / name} ]; do sleep 0.05; done; echo TOOL-{name}"
            return [{"type": "tool_use", "id": f"toolu_{self.calls}", "name": "Bash", "input": {"command": wait, "description": "x"}}]

        if "tool_result" in said:
            for ran, then in (("fa1", "fa2"), ("fa2", "TYPED-A-DONE"), ("fb", "TYPED-B-DONE")):
                if f"TOOL-{ran}" in called:
                    self.asked.append(said)
                    self.calls += 1  # a message id of its own, or Claude Code folds two answers into one
                    return tool(then) if then.startswith("fa") else [{"type": "text", "text": then}]
        for prompt, first, fresh in (("TOOLS-B", "fb", "TOOL-fb" not in json.dumps(messages)),
                                     ("TOOLS-C", "fc", "tool_result" not in said),
                                     ("TOOLS-A", "fa1", "tool_result" not in said)):
            if prompt in said and fresh:
                self.calls += 1
                return tool(first)
        return super().reply(messages)


@contextmanager
def real_cli(api_class: type[real.Api] | None = None) -> Iterator[SimpleNamespace]:
    """Claude Code at its first prompt, with the pane hooks a role's account has, and the API it talks to."""
    with tempfile.TemporaryDirectory(prefix="s1169.", dir="/tmp", ignore_cleanup_errors=True) as raw:  # it writes while it exits
        scratch = Path(raw)
        home, work, state, sessions, files = (scratch / n for n in ("home", "work", "state", "sessions", "files"))
        for made in (home / ".claude", work, state, sessions, files):
            made.mkdir(parents=True)
        api = (api_class or Api)(scratch / "task", files)
        (home / ".claude.json").write_text(json.dumps({
            "hasCompletedOnboarding": True, "numStartups": 5, "bypassPermissionsModeAccepted": True,
            "customApiKeyResponses": {"approved": [KEY[-20:]], "rejected": []},
            "projects": {str(work): {"hasTrustDialogAccepted": True, "hasCompletedProjectOnboarding": True}},
        }), encoding="utf-8")
        nowhere = "http://127.0.0.1:9"  # anything but the loopback API fails here
        env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "LANG": "C.UTF-8", "TERM": "screen-256color",
               "SHELL": "/bin/bash", "ANTHROPIC_API_KEY": KEY,
               "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{api.server_address[1]}",
               "HTTPS_PROXY": nowhere, "HTTP_PROXY": nowhere, "NO_PROXY": "127.0.0.1",
               "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_UPDATES": "1",
               "DISABLE_INSTALLATION_CHECKS": "1", "CLAUDE_CODE_DISABLE_AGENT_VIEW": "1",
               "TICKET_BOARD_PANE_TARGET": TARGET, "TICKET_BOARD_PANE_STATE_DIR": str(state),
               "TICKET_BOARD_PANE_SESSION_DIR": str(sessions)}
        subprocess.run([sys.executable, "-B", str(ROOT / "scripts" / "ticket-board-install-pane-hooks"), "install",
                        "--home", str(home), "--bin-path", str(home / ".local/bin/ticket-board-pane-idle-hook")],
                       env=env, check=True, capture_output=True)
        settings = home / ".claude" / "settings.json"
        settings.write_text(json.dumps({**json.loads(settings.read_text(encoding="utf-8")),
                                        "skipDangerousModePermissionPrompt": True}), encoding="utf-8")
        command = "exec " + shlex.join(["env", "-i", "-C", str(work), *(f"{k}={v}" for k, v in env.items()),
                                        CLI, "--model", "claude-opus-5-5", "--dangerously-skip-permissions"])

        def record() -> dict[str, Any]:
            found = [p for p in state.glob("*.json") if "activity" not in p.name]
            return json.loads(found[0].read_text(encoding="utf-8")) if found else {}

        with Pane(scratch, command=command, session="pgu-main", width=200) as pane:
            pane.tmux("resize-window", "-t", pane.pane, "-y", "50")  # a role's pane, not 20 rows

            def shown(what: str) -> None:
                until(lambda: what in pane.screen(), lambda: f"{what!r} shown: {record()} {pane.screen()!r}")

            def send(text: str) -> None:
                pane.tmux("send-keys", "-t", pane.pane, "-l", text)
                time.sleep(0.3)
                pane.tmux("send-keys", "-t", pane.pane, "Enter")

            def answered(text: str) -> None:
                before = record().get("turn_started_at")
                send(text)
                until(lambda: record().get("turn_started_at") != before and record().get("source") == "claude.Stop",
                      lambda: f"{text} answered: {record()} {pane.screen()!r}")

            shown("❯")
            yield SimpleNamespace(pane=pane, api=api, scratch=scratch, files=files, record=record, send=send,
                                  answered=answered, shown=shown)


def commands(rig: SimpleNamespace, *names: str) -> None:
    """Start one background command for each name; it ends when a file of that name exists."""
    for name in names:
        started = rig.pane.screen().count("STARTED")
        rig.answered(f"RUN-TILL-{name}")
        check(rig.pane.screen().count("STARTED") == started + 1, f"{name} started: {rig.pane.screen()!r}")


def woken(rig: SimpleNamespace, name: str) -> None:
    """The command ends, and the turn Claude Code starts for it has called the API and waits for its reply."""
    calls = rig.api.woken
    (rig.files / name).touch()
    until(lambda: rig.api.woken > calls and rig.record().get("state") == "busy",
          lambda: f"{name} starts a turn: {rig.api.woken} {rig.record()} {rig.pane.screen()!r}")


def left_alone(rig: SimpleNamespace, listener: Any, conn: Any, what: str) -> None:
    for _ in range(3):
        check(work_pause.run(listener, conn) == 0 and rig.record().get("state") == "busy",
              f"{what} is left alone: {rig.record()} {rig.pane.screen()!r}")


def tool_runs(rig: SimpleNamespace, name: str) -> None:
    """The turn's command that waits for the file `name` is running."""
    until(lambda: str(rig.files / name) in subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout,
          lambda: f"{name} runs: {rig.pane.screen()!r}")


def news_joins(rig: SimpleNamespace, listener: Any, conn: Any, command: str, tool: str, then: str) -> None:
    """A command ends while the typed turn runs `tool`; the tool ends, and the news goes with its result."""
    before = rig.record()
    rig.api.asked.clear()
    (rig.files / command).touch()
    time.sleep(1.5)
    (rig.files / tool).touch()
    until(lambda: any("<task-notification>" in said for said in rig.api.asked),
          lambda: f"the news of {command} goes with {tool}'s result: {rig.api.asked} {rig.pane.screen()!r}")
    if then:
        tool_runs(rig, then)
        left_alone(rig, listener, conn, f"the typed turn, {command}'s news in it")
        check({k: rig.record().get(k) for k in ("source", "turn_started_at")}
              == {k: before.get(k) for k in ("source", "turn_started_at")}, f"its record stays: {before} {rig.record()}")


def stop_pause() -> None:
    with real_cli() as rig, temporary_cluster(prefix="s1169", shutdown="immediate") as cluster:
        api = rig.api
        admin = build_board(fixture, cluster, ROOT, "board")
        app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
            database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE))
        document = workflow(ROOT)
        for role in document["roles"]:
            if role["name"] == "main":
                role["runtime"] = "claude"
        app.apply_workflow(document, expected_revision=0, dry_run=False, caller_role="director")

        def tmux(argv: list[str], **_kwargs: Any) -> Any:
            return run_isolated_tmux(rig.pane.server, list(argv[1:]), check=True, text=True, capture_output=True, timeout=5.0)

        gate = nl.PaneActivityGate(
            state_store=nl.PaneHookStateStore(rig.scratch / "state"), role_runtimes={"main": "claude"},
            client_activity_runner=tmux, cursor_position_runner=tmux, capture_pane_runner=tmux, pane_pid_runner=tmux)
        gate.role_targets = {"main": TARGET}
        listener = SimpleNamespace(activity_gate=gate.is_busy, logger=logging.getLogger("s1169"),
                                   activity_hold=SimpleNamespace(_terminal_states=lambda: ["done"]),
                                   sender=lambda _target, _message: None)
        director = psycopg.connect(admin, autocommit=True)
        director.execute("SET ROLE ticket_board_service")
        director.execute("SELECT set_config('ticket_board.caller_role', 'director', false)")
        conn = psycopg.connect(fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener"),
                               autocommit=True)

        def row() -> dict[str, Any]:
            status = json.loads(conn.execute("SELECT ticket_board.work_pause_status()::text").fetchone()[0])
            return next((r for r in status["pause"].get("roles") or [] if r["role"] == "main"), {})

        def stopped(what: str, turns: int = 1) -> None:
            """Each of the turns is interrupted once; the role is then idle on its pane, to the gate and on the board."""
            check(gate.is_busy(TARGET), f"{what}: the gate says busy while it runs: {gate.last_trace(TARGET)}")
            calls, interrupts = api.woken, 0

            def is_over() -> bool:
                nonlocal interrupts
                interrupts += work_pause.run(listener, conn)
                time.sleep(0.5)  # longer than Claude Code takes to start the next turn
                return (interrupts >= turns and row().get("settled") == "idle"
                        and rig.record().get("state") == "idle")
            until(is_over, lambda: f"{what}: stopped after {interrupts} interrupts: {row()} {rig.record()} "
                                   f"{rig.pane.screen()!r}", wait=30)
            for _ in range(6):  # what a waiting command's turn would undo
                time.sleep(0.3)
                check(work_pause.run(listener, conn) == 0 and rig.record().get("state") == "idle"
                      and not gate.is_busy(TARGET), f"{what}: it stays idle: {rig.record()} {rig.pane.screen()!r}")
            check(interrupts == turns, f"{what}: interrupted {interrupts} times, not {turns}")
            check("esc to interrupt" not in rig.pane.screen(), f"{what}: no turn is shown: {rig.pane.screen()!r}")
            check(api.woken <= calls + turns - 1, f"{what}: no turn goes on: {api.woken - calls} further calls")

        commands(rig, "one", "two", "three", "four", "five", "six")
        api.hold.clear()

        woken(rig, "one")
        (rig.files / "two").touch()  # its news waits for the running turn to end
        time.sleep(1.5)
        director.execute("SELECT ticket_board.pause_work('stop', 'a background turn runs')")
        stopped("two commands had ended before the stop", turns=2)

        woken(rig, "three")
        stopped("a command ends during the stop")

        api.hanging.clear()
        api.release.clear()
        rig.send("PAID-THEN-HANG")
        until(api.hanging.is_set, lambda: f"a typed turn runs: {rig.pane.screen()!r}")
        left_alone(rig, listener, conn, "a turn typed during the pause")
        calls = api.woken
        (rig.files / "four").touch()  # ends during that turn: its own turn follows the typed one
        time.sleep(1.5)
        api.release.set()
        until(lambda: api.woken > calls and rig.record().get("state") == "busy",
              lambda: f"the fourth's turn follows: {api.woken} {rig.record()} {rig.pane.screen()!r}")
        stopped("a command ends during a typed turn of the stop")
        check(rig.pane.screen().count(INTERRUPTED) == 4,
              f"four turns were interrupted, and not the typed one: {rig.pane.screen()!r}")

        api.release.set()
        rig.send("TOOLS-A")
        tool_runs(rig, "fa1")
        left_alone(rig, listener, conn, "a typed turn running a command")
        news_joins(rig, listener, conn, "five", "fa1", "fa2")
        (rig.files / "fa2").touch()
        rig.shown("TYPED-A-DONE")
        until(lambda: rig.record().get("state") == "idle", lambda: f"it ends: {rig.record()}")

        api.hanging.clear()
        api.release.clear()
        rig.send("PAID-THEN-HANG")
        until(api.hanging.is_set, lambda: f"a typed turn runs: {rig.pane.screen()!r}")
        rig.send("TOOLS-B")  # waits behind it, typed during the pause as well
        time.sleep(1.0)
        rig.pane.tmux("send-keys", "-t", rig.pane.pane, "Escape")  # the person's own
        tool_runs(rig, "fb")
        left_alone(rig, listener, conn, "a prompt that waited behind the person's own Esc")
        news_joins(rig, listener, conn, "six", "fb", "")
        rig.shown("TYPED-B-DONE")
        until(lambda: rig.record().get("state") == "idle", lambda: f"it ends: {rig.record()}")
        check(work_pause.run(listener, conn) == 0 and row().get("settled") == "idle", f"nothing left to stop: {row()}")
        director.execute("SELECT ticket_board.resume_work('done')")

        rig.answered("RUN-TILL-seven")
        tool_runs(rig, "seven")
        rig.send("TOOLS-C")
        tool_runs(rig, "fc")
        (rig.files / "seven").touch()  # its news waits for the turn, whose own command runs
        time.sleep(1.5)
        director.execute("SELECT ticket_board.pause_work('stop', 'again')")
        stopped("news waited behind a turn that ran a command", turns=2)
        director.execute("SELECT ticket_board.resume_work('done')")

        api.hold.set()
        rig.answered("AFTER-PAUSE")
        director.close()
        conn.close()


def main() -> int:
    if not os.access(CLI, os.X_OK):
        print(f"cannot run: Claude Code is not installed ({CLI})", file=sys.stderr)
        return 1
    stop_pause()
    print(f"OK: {real.CHECKS} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
