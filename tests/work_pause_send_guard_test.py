#!/usr/bin/env python3
"""SYRD-1192: while work is paused directorctl does not message a role by hand, and the Director is told of the User's pause.

A production-built board with its real server and the real notify listener, the real directorctl, and a private tmux
server whose pgu-director and pgu-main panes run the stand-in composer (tests/fixtures/syrd944_composer.py):
* not paused: send, send-file and submit work as before;
* paused by drain and by stop: each of the three refuses, types nothing, says who paused it, when and why, and names
  --user-asked; with that flag it types; the Director's pane, the caller's own pane and foreign sessions are not held;
* the listener's own sends go through during a stop -- the stop notice it types, the Director's notice, submit -- and the
  resume notice arrives;
* a board that cannot be asked, one without the pause, and another project's board: the send goes ahead and says so;
* a pause the User sets, or changes, queues the Director one notice, dropped once that pause ends or changes again;
  one the Director sets queues none.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from draft_splice_test import COMPOSER, DIRECTORCTL, Pane  # noqa: E402
import fixture_processes  # noqa: E402
from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()  # here: the run's owner starts processes before main() does (SYRD-1270)

CHECKS = 0
DIRECTOR, MAIN = "pgu-director:0.0", "pgu-main:0.0"


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


class Panes:
    """The two stand-in composers on one private tmux server, and directorctl run against them."""

    def __init__(self, director: Pane) -> None:
        self.director = director
        self.main_path = director.scratch / "main-submitted.txt"
        director.tmux("new-session", "-d", "-s", "pgu-main", "-x", "300", "-y", "20",
                      f"{sys.executable} -I {COMPOSER} {self.main_path}")
        deadline = time.monotonic() + 5
        while "Stand-in composer" not in director.tmux("capture-pane", "-p", "-t", "=pgu-main:0.0").stdout:
            check(time.monotonic() < deadline, "the main pane's composer started")
            time.sleep(0.05)

    def screen(self, target: str) -> str:
        return self.director.tmux("capture-pane", "-p", "-J", "-t", f"={target}").stdout

    def submitted(self, target: str) -> list[str]:
        time.sleep(0.3)
        path = self.director.submitted_path if target == DIRECTOR else self.main_path
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def env(self, board: str, **extra: str) -> dict[str, str]:
        return {**self.director.env(hold=False), "TICKET_BOARD_URL": board, **extra}

    def run(self, board: str, *args: str, **extra: str) -> subprocess.CompletedProcess:
        return subprocess.run([str(DIRECTORCTL), *args], env=self.env(board, **extra), capture_output=True, text=True,
                              timeout=60)

    def left_in_composer(self, target: str, text: str) -> None:
        self.director.tmux("send-keys", "-t", f"={target}", "-l", text)
        deadline = time.monotonic() + 5
        while text not in self.screen(target) and time.monotonic() < deadline:
            time.sleep(0.05)


class OtherBoard:
    """A board that answers only what it is told to: an older one, or another project's."""

    def __init__(self, project: str, pause: dict | None) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                body = ({"project": project, "assignments": {}} if self.path == "/api/runtime-assignments"
                        else pause if self.path == "/api/work-pause" else None)
                self.send_response(200 if body is not None else 404)
                self.end_headers()
                if body is not None:
                    self.wfile.write(json.dumps(body).encode())

            def log_message(self, *_args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"


class Board:
    def __init__(self, cluster) -> None:
        import ticket_board_write_api_test as fixture
        from assigned_implementation_queue_test import build_board, workflow

        self.fixture = fixture
        self.admin = build_board(fixture, cluster, ROOT, "board")
        self.app = fixture.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
                                          database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board",
                                                                        fixture.SERVICE_ROLE))
        self.server = fixture.TicketBoardServer(("127.0.0.1", 0), self.app, director_notifier=fixture.QuietNotifier())
        fixture.TEST_WRITE_TOKEN = self.server.write_token
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        self.app.apply_workflow(workflow(ROOT), expected_revision=0, dry_run=False, caller_role="director")

    def sql(self, statement: str) -> str:
        return self.fixture.psql(self.admin, statement).strip()

    def pause(self, mode: str, reason: str, by: str) -> dict:
        return self.fixture.post_json(self.base, "/api/tickets/actions/pause_work", {"mode": mode, "reason": reason},
                                      caller=by)["pause"]

    def resume(self, by: str = "director") -> None:
        self.fixture.post_json(self.base, "/api/tickets/actions/resume_work", {"reason": "back"}, caller=by)

    def told(self) -> list[tuple[str, bool]]:
        """The Director's queued word of a pause: each message, and whether it is still worth sending."""
        return [tuple(row) for row in json.loads(self.sql(
            "SELECT coalesce(json_agg(json_build_array(message, ticket_board.work_pause_notice_is_current(payload)) "
            "ORDER BY id), '[]')::text FROM ticket_board.ticket_notification_queue "
            "WHERE payload->>'kind' = 'work_pause_director' AND target_role = 'director';"))]

    def forget_notices(self) -> None:
        self.sql("DELETE FROM ticket_board.ticket_notification_queue;")


def test_the_three_commands(board: Board, panes: Panes) -> None:
    note = panes.director.scratch / "note.txt"
    note.write_text("a note from a file\n", encoding="utf-8")

    done = panes.run(board.base, "send", "main", "before any pause")
    check(done.returncode == 0 and panes.submitted(MAIN) == ["before any pause"] and "paused" not in done.stderr
          and "could not check" not in done.stderr, f"not paused, send is as before: {done.returncode} {done.stderr[-400:]}")
    done = panes.run(board.base, "send-file", MAIN, str(note))
    check(done.returncode == 0 and panes.submitted(MAIN)[-1] == "a note from a file",
          f"not paused, send-file is as before: {done.returncode} {done.stderr[-400:]}")
    panes.left_in_composer(MAIN, "left there")
    done = panes.run(board.base, "submit", MAIN)
    check(done.returncode == 0 and panes.submitted(MAIN)[-1] == "left there",
          f"not paused, submit is as before: {done.returncode} {done.stderr[-400:]}")

    for mode, by in (("drain", "user"), ("stop", "director")):
        board.pause(mode, f"reboot by {by}", by)
        before = panes.submitted(MAIN)
        for command, args in (("send", ("main", "carry on")), ("send-file", (MAIN, str(note))), ("submit", (MAIN,))):
            if command == "submit":
                panes.left_in_composer(MAIN, f"waiting {mode}")
            screen = panes.screen(MAIN)
            done = panes.run(board.base, command, *args, TICKET_BOARD_CALLER_ROLE="director")
            check(done.returncode == 1 and panes.submitted(MAIN) == before and panes.screen(MAIN) == screen,
                  f"{mode}: {command} refuses and types nothing: {done.returncode} {done.stderr[-400:]} "
                  f"{panes.screen(MAIN)!r}")
            check(f"work is paused ({mode}) in pgu: paused by {by} at 20" in done.stderr and f"\"reboot by {by}\"" in done.stderr
                  and "told when work resumes" in done.stderr
                  and f"directorctl {command} --user-asked {args[0]}" in done.stderr,
                  f"{mode}: {command} says who, when, why, and the flag: {done.stderr}")
            done = panes.run(board.base, command, "--user-asked", *args)
            check(done.returncode == 0 and len(panes.submitted(MAIN)) == len(before) + 1,
                  f"{mode}: {command} --user-asked types: {done.returncode} {done.stderr[-400:]} {panes.submitted(MAIN)}")
            before = panes.submitted(MAIN)

        # What no pause holds: the Director's pane, the caller's own, and a session that is no role of this project.
        for args, extra in ((("send", "director", f"to you {mode}"), {"TICKET_BOARD_CALLER_ROLE": "main"}),
                            (("callback", f"called back {mode}"), {"TICKET_BOARD_CALLER_ROLE": "main"})):
            done = panes.run(board.base, *args, **extra)
            check(done.returncode == 0 and panes.submitted(DIRECTOR)[-1] == args[-1],
                  f"{mode}: {args[0]} to the Director goes as before: {done.returncode} {done.stderr[-400:]}")
        done = panes.run(board.base, "send", MAIN, f"to myself {mode}", TICKET_BOARD_CALLER_ROLE="main")
        check(done.returncode == 0 and panes.submitted(MAIN)[-1] == f"to myself {mode}",
              f"{mode}: a role's own pane is not another role's: {done.returncode} {done.stderr[-400:]}")
        panes.director.tmux("new-session", "-d", "-s", "elsewhere", "cat")
        done = panes.run(board.base, "submit", "elsewhere:0.0")
        check(done.returncode == 0 and "paused" not in done.stderr,
              f"{mode}: a session outside the project is not asked about: {done.returncode} {done.stderr[-400:]}")
        panes.director.tmux("kill-session", "-t", "=elsewhere")
        board.resume()

    # A changed mode is said too.
    board.pause("drain", "first", "user")
    board.pause("stop", "now urgent", "user")
    done = panes.run(board.base, "send", "main", "x")
    check(done.returncode == 1 and "work is paused (stop)" in done.stderr and "\"first\"" in done.stderr
          and "Changed to stop by user" in done.stderr and "\"now urgent\"" in done.stderr,
          f"the change of mode is said: {done.stderr}")
    board.resume()


def test_a_board_that_cannot_say(panes: Panes) -> None:
    paused = {"paused": True, "pause": {"mode": "stop", "began_by": "user", "began_at": "now", "reason": "theirs",
                                        "changes": []}}
    for name, url in (("nothing listening", "http://127.0.0.1:9"), ("no pause route", OtherBoard("pgu", None).url),
                      ("another project's", OtherBoard("mefp", paused).url)):
        done = panes.run(url, "send", "main", name)
        check(done.returncode == 0 and panes.submitted(MAIN)[-1] == name and "could not check whether work is paused"
              in done.stderr, f"{name}: the send goes ahead and says it could not check: {done.returncode} {done.stderr[-400:]}")


def test_the_director_is_told(board: Board) -> None:
    board.pause("drain", "before any ticket", "user")  # nothing to hang a notice on, and nothing to hold
    check(board.told() == [], f"a board with no ticket still pauses: {board.told()}")
    board.resume()
    board.fixture.seed_postgres_ticket(board.admin, "PGU-9", title="PGU-9", state="analysis", assignee="director",
                                       commit_exempt=True)
    board.forget_notices()
    board.pause("drain", "a director's drain", "director")
    board.pause("stop", "a director's stop", "director")
    board.resume()
    check(board.told() == [], f"a pause the Director sets and changes tells the Director nothing: {board.told()}")

    board.pause("drain", "reboot tonight", "user")
    board.pause("drain", "again", "user")
    told = board.told()
    check(len(told) == 1 and told[0][1] and "the User set a drain" in told[0][0] and "Reason: reboot tonight" in told[0][0]
          and "start nothing and message no role" in told[0][0],
          f"the User's drain: one notice with mode, reason and what to do: {told}")
    board.pause("stop", "now", "user")
    told = board.told()
    check(len(told) == 2 and [current for _, current in told] == [False, True] and "stop now" in told[1][0]
          and "Reason: now" in told[1][0], f"the User's change of mode: one more, and only it still goes: {told}")
    board.pause("drain", "easing off", "director")
    check([current for _, current in board.told()] == [False, False],
          f"once the Director changes it, the User's word is stale: {board.told()}")
    board.resume()

    board.forget_notices()
    board.pause("drain", "short", "user")
    board.resume()
    check([current for _, current in board.told()] == [False], f"a pause already over is not announced: {board.told()}")

    board.forget_notices()
    board.pause("drain", "mine", "director")
    board.pause("stop", "the User's change", "user")
    told = board.told()
    check(len(told) == 1 and told[0][1] and "Reason: the User's change" in told[0][0],
          f"the User changing the Director's pause tells the Director: {told}")
    board.resume()
    board.forget_notices()


def test_the_listener(board: Board, panes: Panes) -> None:
    import psycopg

    import ticket_board_write_api_test as fixture
    from scripts.ticket_board import delivery_proof, notification_dispatch as nd, notify_listener as nl
    from tmux_socket_cleanup import run_isolated_tmux

    store = nl.PaneHookStateStore(panes.director.scratch / "state")
    for target in (DIRECTOR, MAIN):
        store.write(target, "idle", source="claude.Stop", now=time.time() - 120)
    real = nd.DirectorctlSender(str(DIRECTORCTL), timeout_seconds=30)
    typed: list[tuple[str, str]] = []

    def through(call):
        with mock.patch.dict(os.environ, panes.env(board.base), clear=True):
            return call()

    class Sender:
        """The listener's own sender, against these panes; the pane's hook says a turn ran."""

        def __call__(self, target, message):
            result = through(lambda: real(target, message))
            typed.append((target, message))
            store.write(target, "busy", source="claude.UserPromptSubmit")
            store.write(target, "idle", source="claude.Stop")
            return result

    def tmux(argv, **kwargs):
        assert argv[0] == "tmux", argv
        return run_isolated_tmux(panes.director.server, argv[1:], **kwargs)

    gate = nl.PaneActivityGate(state_store=store, client_activity_runner=tmux, cursor_position_runner=tmux,
                               capture_pane_runner=tmux, pane_pid_runner=tmux, process_table_reader=lambda: [],
                               sleeper=lambda _s: None, director_startup_hold_seconds=0,
                               role_runtimes={"director": "claude", "main": "claude"})
    gate.role_targets = {"director": DIRECTOR, "main": MAIN}
    listener = nl.TicketBoardNotifyListener(
        conninfo=board.url, project="pgu", sender=Sender(), activity_gate=gate.is_working,
        target_exists=lambda target: target in (DIRECTOR, MAIN), poll_seconds=0,
        submission_confirm_seconds=0.4, submission_poll_seconds=0.05)
    listener.delivery_submitter = lambda _target: None

    def one_pass() -> None:
        board.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE coalesce(payload->>'kind', '') "
                  "NOT IN ('work_pause_director', 'work_resumed'); "
                  "UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp();")
        with psycopg.connect(board.url, autocommit=True) as conn:
            listener.refresh_workflow(conn)
            delivery_proof.run(listener, conn)
            listener.process_due_notifications(conn)

    def typed_to(target: str, words: str) -> list[str]:
        return [message for to, message in typed if to == target and words in message]

    # main is in a turn on its ticket when the User stops all work.
    fixture.seed_postgres_ticket(board.admin, "PGU-1", title="PGU-1", state="in_progress", assignee="main",
                                 commit_exempt=True)
    board.forget_notices()
    store.write(MAIN, "busy", source="claude.UserPromptSubmit")
    time.sleep(0.1)
    board.pause("stop", "reboot now", "user")
    one_pass()  # main's turn is interrupted; the Director is told
    store.write(MAIN, "idle", source="claude.Stop")
    one_pass()  # the interrupted turn has ended: main is told
    one_pass()
    check(len(typed_to(MAIN, "WORK PAUSED")) == 1 and "reboot now" in "".join(panes.submitted(MAIN) + [panes.screen(MAIN)]),
          f"the stop notice the listener types during a stop arrives in main's pane: {typed} {panes.screen(MAIN)!r}")
    check(len(typed_to(DIRECTOR, "the User set stop now")) == 1,
          f"the Director is told exactly once, through the listener's directorctl: {typed}")
    shown = panes.submitted(DIRECTOR)[-1]  # what the Director's pane took: only a notice's first 200 characters
    check("the User set stop now" in shown and "start nothing and message no role" in shown and "Reason: reboot now" in shown,
          f"mode, what to do and the reason all reach the Director's pane: {shown!r}")

    # The listener's two submit presses go through too.
    for name, press in (("submit", lambda: real.submit(MAIN)),
                        ("submit_only", lambda: real.submit_only(MAIN, "half a notice"))):
        panes.director.tmux("send-keys", "-t", f"={MAIN}", "C-u")
        panes.left_in_composer(MAIN, "half a notice")
        before = len(panes.submitted(MAIN))
        try:
            through(press)
        except subprocess.CalledProcessError as exc:
            check(False, f"the listener's {name} during a stop was refused: {exc.returncode} {exc.stderr}")
        check(panes.submitted(MAIN)[before:] == ["half a notice"], f"the listener's {name} presses during a stop")

    board.resume("user")
    for _ in range(2):
        one_pass()
    check(len(typed_to(MAIN, "WORK RESUMED")) == 1, f"the resume notice arrives: {typed}")
    check(len(typed_to(DIRECTOR, "WORK PAUSED")) == 1, f"and the Director is not told again: {typed}")

    # With every ticket done the Director's notice still has one to hang on, and still arrives.
    board.sql("BEGIN; SET LOCAL session_replication_role = replica; UPDATE ticket_board.tickets SET state = 'done', "
              "assignee = 'unassigned'; COMMIT;")
    board.pause("drain", "nothing open", "user")
    one_pass()
    check(len(typed_to(DIRECTOR, "Reason: nothing open")) == 1, f"a board with only done tickets still tells: {typed}")
    board.resume()


def main() -> int:
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    from temporary_cluster import temporary_cluster

    with temporary_cluster(prefix="s1192", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="s1192.", dir="/tmp") as raw, Pane(Path(raw), width=300) as director:
        board, panes = Board(cluster), Panes(director)
        try:
            test_the_director_is_told(board)  # first: it starts with no ticket
            test_the_three_commands(board, panes)
            test_a_board_that_cannot_say(panes)
            test_the_listener(board, panes)
        finally:
            board.server.shutdown()
    print(f"work_pause_send_guard_test: ok ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
