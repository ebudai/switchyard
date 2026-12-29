#!/usr/bin/env python3
"""SYRD-1183: the listener types nothing into a paused Codex turn, and an interrupted agy pane gets its notice.

Both faults were seen on SYRD-1128's real CLIs. Codex can stand still in the middle of an answer: with its busy record two
minutes old the gate took that for an interrupted turn, wrote idle over the record and let a notice, a `/clear` or a
runtime switch into the live turn. agy runs no hook when Escape stops its turn, so its busy record held every notice until
somebody typed in the pane.

Real here: the listener's rounds, its gate, the hook state files, a tmux server of the test's own, the board and its
database, and the switch's own preflight. The CLIs are stand-ins that draw screens recorded from the real ones
(tests/fixtures/syrd1128_*.json, syrd1183_states.json, syrd756_interrupt_screens.json) and write down every line typed into them, so "nothing was
typed" is what the program in the pane read. Only the records are old: written as if minutes ago.

* **Held, through several looks:** a paused Codex answer, with its busy record old or already written idle by an older
  listener; a Codex turn with nothing answered yet; one at 40 columns; Codex 0.166, whose paused turn cannot be told from
  an interrupted one; a paused Claude turn; an agy turn; a Codex and a Claude turn under the shortcut help, a Codex turn with
  messages waiting, and one in a pane of 22 columns. The record of each stays as it was.
* **Served, with nobody typing:** agy, Codex, Codex 0.166 and Claude after an interrupted turn, and a Codex conversation
  whose name says "esc to interrupt"; an idle Codex pane whose last command quotes the status row.
* **Once the turn ends,** each held notice goes out, once: the Codex turn by its Stop hook, the agy turn by Escape alone. The
  ephemeral Codex role's `/clear` comes first, and only then.
* **A runtime switch** is refused as busy while the turn is on the screen, and not after it.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
sys.dont_write_bytecode = True

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402
import fixture_processes  # noqa: E402

isolate_tmux_bus()
for _name in [key for key in os.environ if key.startswith(("TICKET_BOARD_", "PGU_TICKET_BOARD_", "SWITCHYARD_", "DIRECTORCTL"))]:
    del os.environ[_name]

CHECKS = 0
AGY = json.loads((ROOT / "tests/fixtures/syrd1128_agy_interrupt.json").read_text())["screens"]
CODEX = json.loads((ROOT / "tests/fixtures/syrd1128_codex_screens.json").read_text())["screens"]
STATES = json.loads((ROOT / "tests/fixtures/syrd1183_states.json").read_text())["screens"]
OTHERS = json.loads((ROOT / "tests/fixtures/syrd756_interrupt_screens.json").read_text())["screens"]
#: A resumed or interrupted conversation named by a first prompt that says the footer's words.
NAMED = {**CODEX["interrupted"], "rows": [row.replace("PROBE-BUSY please start on the long task", "does esc to interrupt work")
                                          for row in CODEX["interrupted"]["rows"]]}
CODEX_BUSY, CLAUDE_BUSY, AGY_BUSY = ("busy", "codex.UserPromptSubmit"), ("busy", "claude.UserPromptSubmit"), ("busy", "gemini.PreInvocation")
RECOVERED = ("idle", "listener.stale_codex_busy_recovery")

#: Each pane: role -> (what it is, its CLI, its record, its screen). The board's own roles, a round of the listener each.
HELD = [
    {"main": ("a paused Codex answer", "codex", CODEX_BUSY, CODEX["answer paused"]),
     "app": ("a paused Codex answer, its record written idle", "codex", RECOVERED, CODEX["answer paused"]),
     "ops": ("a Codex turn, nothing answered yet", "codex", CODEX_BUSY, CODEX["nothing answered yet"]),
     "audit": ("a paused Claude turn", "claude", CLAUDE_BUSY, OTHERS["claude"]["busy"]),
     "inspector": ("an agy turn", "agy", AGY_BUSY, AGY["answering"]),
     "director": ("Codex 0.166, a paused answer", "codex", CODEX_BUSY, OTHERS["codex"]["busy"])},
    {"main": ("a paused Codex answer, 40 columns", "codex", CODEX_BUSY, CODEX["answer paused, 40 columns"]),
     "app": ("a paused Codex answer, help open", "codex", CODEX_BUSY, STATES["codex, text: busy, help open"]),
     "ops": ("a Codex turn, two messages waiting", "codex", CODEX_BUSY, STATES["codex, waiting: busy, 2 queued"]),
     "audit": ("a Claude turn, help open", "claude", CLAUDE_BUSY, STATES["claude, text: busy, help open"]),
     "inspector": ("a Codex turn, 22 columns", "codex", CODEX_BUSY, STATES["codex, waiting: busy, 22 columns"])},
]
SERVED = {
    "main": ("a Codex conversation named after the footer", "codex", CODEX_BUSY, NAMED),
    "app": ("Codex after an interrupted turn", "codex", CODEX_BUSY, CODEX["interrupted"]),
    "ops": ("agy after its command was interrupted", "agy", AGY_BUSY, AGY["interrupted_command"]),
    "audit": ("Claude after an interrupted turn", "claude", CLAUDE_BUSY, OTHERS["claude"]["interrupted"]),
    "inspector": ("agy after an interrupted turn", "agy", AGY_BUSY, AGY["interrupted_answer"]),
    "director": ("Codex 0.166 after an interrupted turn", "codex", CODEX_BUSY, OTHERS["codex"]["interrupted"]),
}
QUOTED = {"main": ("an idle Codex pane whose last command quotes the status row", "codex", ("idle", "codex.Stop"),
                   STATES["codex, quote: a command that prints the status row"])}
#: What each held pane shows once its turn is over, and the record its hook then writes; None: no hook runs.
ENDED = {"codex": (CODEX["interrupted"], ("idle", "codex.Stop")), "claude": (OTHERS["claude"]["interrupted"], ("idle", "claude.Stop")),
         "agy": (AGY["interrupted_answer"], None)}

STAND_IN = r'''
import json, os, sys, termios, threading, time, tty
pane = sys.argv[1]
tty.setcbreak(0)
lock = threading.Lock()
def draw():
    screen = json.load(open(pane + ".json"))
    x, y = screen["cursor"]
    with lock:
        sys.stdout.write("\x1b[?7l\x1b[2J\x1b[H" + "\r\n".join(screen["rows"]) + f"\x1b[{y + 1};{x + 1}H"); sys.stdout.flush()
def watch():
    seen = None
    while True:
        now = os.stat(pane + ".json").st_mtime_ns
        if now != seen:
            seen = now; draw()
        time.sleep(0.05)
threading.Thread(target=watch, daemon=True).start()
line = b""
while True:
    got = os.read(0, 4096)
    line += got
    while b"\n" in line or b"\r" in line:
        cut = min(at for at in (line.find(b"\n"), line.find(b"\r")) if at >= 0)
        with open(pane + ".typed", "ab") as out: out.write(line[:cut] + b"\n")
        line = line[cut + 1:]
    draw()
'''


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Rig:
    def __init__(self, tmp: Path, cluster: Any) -> None:
        import ticket_board_write_api_test as fixture
        from assigned_implementation_queue_test import build_board, workflow
        from scripts.ticket_board import notify_listener as nl

        self.tmp, self.nl, self.fixture = tmp, nl, fixture
        self.real_tmux = shutil.which("tmux")
        assert self.real_tmux, "no tmux binary on PATH"
        bindir, self.socket = tmp / "bin", tmp / "s"
        for path in (bindir, tmp / "panes", tmp / "hooks", tmp / "home"):
            path.mkdir()
        os.environ.pop("TMUX", None)
        os.environ.update(TMUX_TMPDIR=str(tmp / "home"), HOME=str(tmp / "home"), PATH=f"{bindir}:{os.environ['PATH']}")
        (bindir / "tmux").write_text(f'#!/bin/sh\nexec {shlex.quote(self.real_tmux)} -S {shlex.quote(str(self.socket))} "$@"\n')
        (tmp / "stand_in.py").write_text(STAND_IN)
        for cli in ("agy", "claude", "codex"):
            (bindir / cli).write_text(f'#!/bin/bash\nexec -a {cli} /usr/bin/python3 -I {tmp / "stand_in.py"} "$@"\n')
        for program in bindir.iterdir():
            program.chmod(0o755)
        self.bindir = bindir
        self.admin = build_board(fixture, cluster, ROOT, "board")
        self.app = fixture.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
                                          database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE))
        self.server = fixture.TicketBoardServer(("127.0.0.1", 0), self.app, director_notifier=fixture.QuietNotifier())
        fixture.TEST_WRITE_TOKEN = self.server.write_token
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.document = workflow(ROOT)
        for role in self.document["roles"]:
            if role["name"] == "main":
                role.update(runtime="codex", ephemeral=True)
        self.app.apply_workflow(self.document, expected_revision=0, dry_run=False, caller_role="director")
        self.listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        self.store = nl.PaneHookStateStore(tmp / "hooks")
        self.ticket = 900
        assert self.tmux("-f", "/dev/null", "new-session", "-d", "-x", "160", "-y", "46", "-s", "keep").returncode == 0
        self.tmux("set-option", "-g", "default-size", "160x46")

    def tmux(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([self.real_tmux, "-S", str(self.socket), *args], capture_output=True, text=True)

    def sql(self, statement: str) -> str:
        return self.fixture.psql(self.admin, statement).strip()

    # -- panes ------------------------------------------------------------------------------------------------------
    def draw(self, role: str, screen: dict) -> None:
        path = self.tmp / "panes" / f"{role}.json"
        path.with_suffix(".new").write_text(json.dumps({"rows": screen["rows"], "cursor": screen["cursor"]}))
        path.with_suffix(".new").replace(path)

    def start(self, panes: dict[str, tuple]) -> None:
        for role, (name, cli, (state, source), screen) in panes.items():
            self.draw(role, screen)
            made = self.tmux("new-session", "-d", "-x", "160", "-y", "46", "-s", f"pgu-{role}", str(self.bindir / cli),
                             str(self.tmp / "panes" / role))
            check(made.returncode == 0, made.stderr)
            self.store.write(f"pgu-{role}:0.0", state, source=source, now=time.time() - 200)
        for role, (name, _cli, _record, screen) in panes.items():
            last = [row for row in screen["rows"] if row.strip()][-1].rstrip()
            self.wait(lambda: last in self.tmux("capture-pane", "-p", "-t", f"pgu-{role}").stdout, f"{name}: drawn", 20)

    def stop(self, panes: dict[str, tuple]) -> None:
        for role in panes:
            self.tmux("kill-session", "-t", f"=pgu-{role}")
            (self.tmp / "panes" / f"{role}.typed").unlink(missing_ok=True)

    def typed(self, role: str) -> list[str]:
        """What the program in the role's pane was typed: the first word of each line."""
        path = self.tmp / "panes" / f"{role}.typed"
        return [(line.split() or [""])[0] for line in path.read_text().splitlines()] if path.exists() else []

    def record(self, role: str) -> tuple[str, str]:
        state = self.store.read(f"pgu-{role}:0.0")
        return state.state, state.source

    @staticmethod
    def wait(done: Any, what: str, seconds: float) -> None:
        end = time.monotonic() + seconds
        while not done():
            check(time.monotonic() < end, f"in time: {what}")
            time.sleep(0.05)

    # -- the listener -----------------------------------------------------------------------------------------------
    def send(self, target: str, message: str) -> dict:
        """directorctl's part: the text and Enter. A prompt begins a turn, which the CLI's hook records."""
        self.tmux("send-keys", "-t", target, "-l", message)
        self.tmux("send-keys", "-t", target, "Enter")
        if not message.startswith("/"):
            self.store.write(target, "busy", source=f"{self.clis[target]}.UserPromptSubmit")
        return {}

    def listen(self, panes: dict[str, tuple]) -> Any:
        """A listener on these panes, with the gate `main` gives it but for the runtimes: a role here runs what is drawn."""
        targets = {role: f"pgu-{role}:0.0" for role in panes}
        self.clis = {targets[role]: {"agy": "gemini"}.get(cli, cli) for role, (_name, cli, _record, _screen) in panes.items()}
        gate = self.nl.PaneActivityGate(state_store=self.store, role_runtimes={role: cli for role, (_n, cli, _r, _s) in panes.items()},
                                        director_startup_hold_seconds=0)
        gate.role_targets = targets
        self.looks: dict[str, list[str]] = {target: [] for target in targets.values()}
        record = gate._record_trace

        def seen(target: str, trace: Any) -> bool:
            self.looks[target].append(trace.reason)
            return record(target, trace)

        gate._record_trace = seen
        listener = self.nl.TicketBoardNotifyListener(
            conninfo=self.listener_url, project="pgu", sender=self.send, activity_gate=gate.is_working,
            target_exists=lambda _target: True, poll_seconds=0, submission_confirm_seconds=0.3, submission_poll_seconds=0.05)
        listener.delivery_submitter = lambda _target: None
        listener.role_targets = targets
        listener._wait_timeout_seconds = lambda _conn: 0.05  # the rounds follow each other
        return listener

    def rounds(self, listener: Any, done: Any, what: str, seconds: float = 45) -> None:
        """Whole listener rounds until `done`; what a pane held is due again at once."""
        import psycopg

        end = time.monotonic() + seconds
        with psycopg.connect(self.admin, autocommit=True) as conn:
            while not done():
                check(time.monotonic() < end, f"in time: {what}: looks {self.looks}")
                conn.execute("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp()")
                listener.listen_once(max_notifications=1000)

    def notices(self, roles: list[str]) -> dict[str, str]:
        """A new ticket for each role, and the notice of it; main's is the hand-over an ephemeral role is cleared for."""
        given = {}
        for role in roles:
            self.ticket += 1
            given[role] = f"PGU-{self.ticket}"
            state = {"director": "analysis", "audit": "audit", "inspector": "inspection"}.get(role, "in_progress")
            self.fixture.seed_postgres_ticket(self.admin, given[role], title="T", state=state, assignee=role)
        self.sql("DELETE FROM ticket_board.ticket_notification_queue;")
        for role, ticket in given.items():
            state = self.sql(f"SELECT state FROM ticket_board.tickets WHERE id = '{ticket}';")
            payload = json.dumps({"kind": "transition", "old_state": "backlog", "new_state": state})
            self.sql("INSERT INTO ticket_board.ticket_notification_queue (ticket_id, kind, target_role, message, payload, dedupe_key) "
                     f"VALUES ('{ticket}', 'transition', '{role}', '{ticket} -- T', '{payload}', '{ticket}');")
        return given

    def close_tickets(self) -> None:
        """Out of the next case's way, without the board's rules for closing one."""
        self.sql("SET session_replication_role = replica; UPDATE ticket_board.tickets SET state = 'done', assignee = 'director' WHERE state NOT IN ('done', 'cancelled');")
        self.sql("DELETE FROM ticket_board.ticket_notification_queue;")

    def switch_is_busy(self) -> bool:
        """Whether set-role-runtime, asked to move main to Claude, refuses because the pane is busy."""
        from scripts import role_runtime, team_launcher as launcher

        path = self.tmp / "pgu.json"
        path.write_text(json.dumps({"project": "pgu", "board_url": "http://127.0.0.1:1/", "session_dir": str(self.tmp / "sessions"),
                                    "desktop_access": {"mode": "headless"}, "presentation": {}, "roles": [
                                        {"role": "main", "slot": 0, "workdir": str(self.tmp / "home"), "cli": ["codex"],
                                         "live_commands": ["codex"], "target": "pgu-main:0.0", "tmux_session": "pgu-main"}]}))
        found, _document = role_runtime.preflight(
            launcher.load_project_config("pgu", path), config_path=path, role_name="main", runtime="claude",
            pane_state_dir=self.tmp / "hooks", workflow_reader=lambda **_kw: (self.document, 1))
        check(found.busy == any("is busy; wait for an idle checkpoint" in blocker for blocker in found.blockers),
              f"what the look says is what refuses: {found.busy} {found.blockers}")
        return found.busy


def held(rig: Rig, panes: dict[str, tuple]) -> None:
    rig.start(panes)
    before = {role: rig.record(role) for role in panes}
    given, listener = rig.notices(list(panes)), rig.listen(panes)
    # Three looks at every pane, or a line typed into one, whichever comes first.
    rig.rounds(listener, lambda: any(rig.typed(role) for role in panes)
               or all(len(looks) >= 3 for looks in rig.looks.values()), "each pane was looked at three times")
    typed = {panes[role][0]: rig.typed(role) for role in panes if rig.typed(role)}
    check(not typed, f"nothing was typed into a turn: {typed}")
    changed = {panes[role][0]: rig.record(role) for role in panes if rig.record(role) != before[role]}
    check(not changed, f"and no record was written over: {changed}")
    shown = {role for role in panes if set(rig.looks[f"pgu-{role}:0.0"]) == {"turn_on_screen"}}
    untold = {role for role, (name, cli, _r, _s) in panes.items() if cli == "agy" or "0.166" in name or "help open" in name}
    check(shown == set(panes) - untold, f"each is held for the turn it shows: {rig.looks}")
    check(rig.switch_is_busy(), "a runtime switch is refused as busy")
    # The turns end.
    for role, (_name, cli, _record, _screen) in panes.items():
        screen, record = ENDED[cli]
        rig.draw(role, screen)
        if record is not None:
            rig.store.write(f"pgu-{role}:0.0", record[0], source=record[1])
    time.sleep(0.3)
    check(not rig.switch_is_busy(), "and is not once the turn has ended")
    rig.rounds(listener, lambda: all(given[role] in rig.typed(role) for role in panes), "each held notice goes out")
    wanted = {role: ["/clear", given[role]] if role == "main" else [given[role]] for role in panes}
    got = {role: rig.typed(role) for role in panes}
    check(got == wanted, f"once, main's after its clear: {got}")
    rig.close_tickets()
    rig.stop(panes)


def served(rig: Rig, panes: dict[str, tuple], reasons: dict[str, str]) -> None:
    rig.start(panes)
    given, listener = rig.notices(list(panes)), rig.listen(panes)
    rig.rounds(listener, lambda: all(given[role] in rig.typed(role) for role in panes), "each notice goes out")
    looks = {role: rig.looks[f"pgu-{role}:0.0"][0] for role in panes}
    check(looks == reasons, f"at the first look: {looks}")
    rig.close_tickets()
    rig.stop(panes)


def main() -> int:
    from temporary_cluster import temporary_cluster

    logging.disable(logging.WARNING)
    with temporary_cluster(prefix="s1183.", shutdown="immediate") as cluster, tempfile.TemporaryDirectory(prefix="s1183t.") as raw:
        rig = Rig(Path(raw), cluster)
        try:
            for panes in HELD:
                held(rig, panes)
            served(rig, SERVED, {"main": "stale_codex_busy_recovered", "app": "stale_codex_busy_recovered",
                                 "ops": "stale_agy_busy", "audit": "stale_claude_busy", "inspector": "stale_agy_busy",
                                 "director": "stale_codex_busy_recovered"})
            served(rig, QUOTED, {"main": "working_timer_idle"})
        finally:
            rig.tmux("kill-server")
            rig.server.shutdown()
            rig.server.server_close()
    print(f"listener_turn_screen_live_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
