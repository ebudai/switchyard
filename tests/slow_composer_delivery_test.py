#!/usr/bin/env python3
"""SYRD-979: a notice a slow CLI is still drawing is delivered once, never reported as a splice, never left to hold its pane.

Live (2026-12-04, host load 17, the first notices after a reboot and a resume): two notices were typed into idle panes,
read as someone's draft before they were drawn, and left unsubmitted; every retry then found "a draft", which was the
notice itself, and the Director was told of a half-written message nobody had written.

A production-built board with the real notify listener and activity gate, the real directorctl, and a private tmux pane
whose composer draws as Claude Code does (tests/fixtures/syrd944_composer.py), slowly where a case says so:
* drawn late, in pieces: delivered once, nobody told of a splice;
* not drawn within directorctl's guard: nothing pressed, nothing typed behind it, then finished once it is there;
* left alone in the composer with no record of it (an older release's), direct or staged: finished, not typed again;
* a splice directorctl reported that is the notice alone: finished, not reported;
* with a person's text in the composer: never submitted, and a real splice is reported once;
* directorctl: the last look before submit, a slow clear after Enter, the cursor and the screen read in one command;
* a composer that can be read before the keys and not after them (SYRD-982): no Enter (77), nothing submitted; the
  listener parks the notice and finishes it once the composer reads again.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from draft_splice_test import DIRECTORCTL, DRAFT, NOTICE, Pane  # noqa: E402
from scripts.ticket_board import delivery_proof, pane_composer  # noqa: E402
from tmux_socket_cleanup import run_isolated_tmux  # noqa: E402
import fixture_processes  # noqa: E402

TMUX = shutil.which("tmux") or "tmux"

CHECKS = 0
TARGET = "pgu-main:0.0"


def unreadable_after_first_look(directory: Path) -> str:
    """A `tmux` for PATH that answers the first cursor read (directorctl's look before the keys) and refuses every
    later one: a composer nobody can read once the notice is typed. Returns the directory to put first on PATH."""
    directory.mkdir(parents=True, exist_ok=True)
    looked = directory / "looked"
    looked.unlink(missing_ok=True)
    (directory / "tmux").write_text(
        "#!/bin/bash\n"
        f'case "$*" in *cursor_x*) [ -e {looked} ] && exit 1; : > {looked} ;; esac\n'
        f'exec {TMUX} "$@"\n', encoding="utf-8")
    (directory / "tmux").chmod(0o755)
    return str(directory)


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


class Rig:
    """A real board and its real listener, whose main pane is the stand-in composer of the case at hand."""

    def __init__(self, cluster, scratch: Path) -> None:
        import ticket_board_write_api_test as fixture
        from assigned_implementation_queue_test import build_board, workflow
        from scripts.ticket_board import notify_listener as nl
        from scripts.ticket_board import notification_dispatch as nd

        self.fixture, self.nl, self.scratch = fixture, nl, scratch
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
        self.store = nl.PaneHookStateStore(scratch / "state")
        self.store.write(TARGET, "idle", source="claude.Stop", now=time.time() - 120)
        self.pane: Pane | None = None
        self.typed: list[str] = []  # what the listener handed directorctl for the main pane
        self.say_splice = False
        self.path = ""  # a directory put first on directorctl's PATH, for a case's own tmux
        rig, real = self, nd.DirectorctlSender(str(DIRECTORCTL), timeout_seconds=30)

        class Sender:
            """The real sender, through the case's own tmux server; the pane's hook says when a turn started."""

            def __call__(self, target, message):
                if target != TARGET:
                    return {}
                rig.typed.append(message)
                if rig.say_splice:  # what an unlucky look said of a notice alone in its composer
                    rig.pane.type(message)
                    raise subprocess.CalledProcessError(76, ["directorctl"], output=f"directorctl: typed {message}\n",
                                                        stderr="")
                return self._run(lambda: real(target, message))

            def submit_only(self, target, composer):
                return self._run(lambda: real.submit_only(target, composer))

            def _run(self, call):
                before = len(rig.pane.submitted())
                try:
                    env = rig.pane.env(hold=False)
                    if rig.path:
                        env["PATH"] = f"{rig.path}:{env['PATH']}"
                    with mock.patch.dict(os.environ, env, clear=True):
                        return call()
                finally:
                    if len(rig.pane.submitted()) > before:
                        rig.store.write(TARGET, "busy", source="claude.UserPromptSubmit")

        def tmux(argv, **kwargs):
            assert argv[0] == "tmux", argv
            return run_isolated_tmux(rig.pane.server, argv[1:], **kwargs)

        gate = nl.PaneActivityGate(state_store=self.store, client_activity_runner=tmux, cursor_position_runner=tmux,
                                   capture_pane_runner=tmux, process_table_reader=lambda: [], sleeper=lambda _s: None,
                                   role_runtimes={role: "claude" for role in ("main", "app", "ops", "director")})
        self.gate = gate
        self.listener = nl.TicketBoardNotifyListener(
            conninfo=self.url, project="pgu", sender=Sender(),
            activity_gate=gate.is_working, target_exists=lambda _t: True, poll_seconds=0,
            submission_confirm_seconds=0.4, submission_poll_seconds=0.05)

    def sql(self, statement: str) -> str:
        return self.fixture.psql(self.admin, statement).strip()

    def one_pass(self) -> None:
        """One iteration of the listener's loop for main's notices: the proof pass, then what is due."""
        import psycopg

        self.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE target_role NOT IN ('main', 'director'); "
                 "UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                 "WHERE target_role = 'main' AND last_error IS DISTINCT FROM 'unsubmitted_in_composer'; "
                 "UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() + interval '1 hour' "
                 "WHERE target_role = 'director';")  # kept, to be read; this rig has no Director pane
        with psycopg.connect(self.url, autocommit=True) as conn:
            self.listener.refresh_workflow(conn)
            delivery_proof.run(self.listener, conn)
            self.listener.process_due_notifications(conn)

    def route(self, ticket: str, title: str = "") -> None:
        self.fixture.seed_postgres_ticket(self.admin, ticket, title=title or ticket, state="analysis", assignee="director",
                                          commit_exempt=True)
        self.fixture.post_json(self.base, f"/api/tickets/{ticket}/actions/route", {"state": "in_progress", "assignee": "main"},
                               caller="director")

    def message(self, ticket: str) -> str:
        return self.sql("SELECT message FROM ticket_board.ticket_notification_queue WHERE target_role = 'main' "
                        f"AND ticket_id = '{ticket}' ORDER BY id LIMIT 1;")

    def told(self) -> int:
        return int(self.sql("SELECT count(*) FROM ticket_board.draft_splices;"))

    def proofs(self, ticket: str) -> str:
        return self.sql("SELECT coalesce(string_agg(state, ','), '') FROM ticket_board.notification_proofs "
                        f"WHERE ticket_id = '{ticket}';")

    def finish(self, ticket: str) -> None:
        self.fixture.post_json(self.base, f"/api/tickets/{ticket}/actions/force_move",
                               {"state": "done", "assignee": "unassigned"}, caller="director")
        self.sql("DELETE FROM ticket_board.ticket_notification_queue;")
        self.store.write(TARGET, "idle", source="claude.Stop", now=time.time() - 1)
        self.typed.clear()
        self.listener.dispatch.undrawn.clear()


def test_the_listener(rig: Rig) -> None:
    def pane(**kwargs) -> Pane:
        rig.pane = Pane(rig.scratch, session="pgu-main", width=300, **kwargs)
        return rig.pane

    # 1. Drawn late: nothing at the old single look's time, then a piece, then whole.
    with pane(slow="0.5,1.2") as live:
        rig.route("PGU-801")
        notice = rig.message("PGU-801")
        rig.one_pass()
        check(live.submitted() == [notice] and rig.typed == [notice] and rig.told() == 0,
              f"a notice drawn slowly is delivered once, no splice told: {live.submitted()} {rig.typed} {rig.told()}")
        rig.finish("PGU-801")

    # 2. Not drawn within directorctl's guard.
    with pane(slow="8,0.1") as live:
        rig.route("PGU-802")
        notice = rig.message("PGU-802")
        rig.one_pass()
        check(live.submitted() == [] and rig.proofs("PGU-802") == "unsubmitted" and rig.told() == 0,
              f"not drawn yet: no Enter, no splice told, the notice parked: {live.submitted()} {rig.proofs('PGU-802')} {rig.told()}")
        rig.sql("SELECT ticket_board.enqueue_notification('PGU-802', 'ticket_update', 'main', 'PGU-802 has a new comment', "
                "'{}'::jsonb, 'syrd979-second');")
        rig.one_pass()
        check(rig.typed == [notice], f"and nothing else is typed behind it meanwhile: {rig.typed}")
        check(live.wait_for(notice, 12), "then the CLI draws it")
        rig.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE dedupe_key = 'syrd979-second';")
        rig.one_pass()
        check(live.submitted() == [notice] and rig.typed == [notice] and rig.told() == 0,
              f"and the next pass finishes it, typing nothing: {live.submitted()} {rig.typed} {rig.told()}")
        rig.finish("PGU-802")

    # 3. Left alone in its composer with no record of the send: the running release's, or a listener stopped in the middle.
    for ticket, title in (("PGU-803", "PGU-803"), ("PGU-804", "a title long enough to be staged " * 8)):
        with pane() as live:
            rig.route(ticket, title)
            notice = rig.message(ticket)
            left = notice
            if len(notice) > 200:
                staged = live.tmpdir / "directorctl_payload.Ab12Cd.txt"
                staged.write_text(notice, encoding="utf-8")
                left = f"please read {staged} ({' '.join(notice.split())[:120].strip()})"
            live.type(left)
            rig.one_pass()
            rig.one_pass()
            check(live.submitted() == [left] and rig.typed == [] and rig.told() == 0,
                  f"a notice left alone in the composer ({'staged' if left != notice else 'direct'}) is finished, not held "
                  f"on, not typed again: {live.submitted()} {rig.typed} {rig.told()}")
            rig.finish(ticket)

    # 4. directorctl said a splice, and the composer holds the notice alone.
    with pane() as live:
        rig.route("PGU-805")
        notice = rig.message("PGU-805")
        rig.say_splice = True
        rig.one_pass()
        rig.say_splice = False
        check(rig.told() == 0 and rig.proofs("PGU-805") == "unsubmitted",
              f"a reported splice that is the notice alone is not told: {rig.told()} {rig.proofs('PGU-805')}")
        rig.one_pass()
        check(live.submitted() == [notice] and rig.typed == [notice], f"it is finished: {live.submitted()} {rig.typed}")
        rig.finish("PGU-805")

    # 5. A person's text with the notice, left there: never submitted, whoever wrote first.
    with pane() as live:
        rig.route("PGU-806")
        notice = rig.message("PGU-806")
        live.type(notice + " and a person's words")
        for _ in range(3):
            rig.one_pass()
        check(live.submitted() == [] and rig.typed == [] and "and a person's words" in live.screen(),
              f"the notice with a person's text is theirs: nothing pressed, typed or changed: {live.submitted()} {rig.typed}")
        rig.finish("PGU-806")

    # 6. SYRD-982: readable before the keys, unreadable after them -- no Enter on a composer nobody can see; parked, and
    # finished once it reads again.
    with pane() as live:
        rig.route("PGU-808")
        notice = rig.message("PGU-808")
        rig.path = unreadable_after_first_look(rig.scratch / "unreadable-808")
        try:
            rig.one_pass()
        finally:
            rig.path = ""
        check(live.submitted() == [] and rig.typed == [notice] and rig.proofs("PGU-808") == "unsubmitted"
              and rig.told() == 0 and notice in live.screen(),
              f"unreadable after the keys: no Enter, nothing told, the notice parked by what was typed: "
              f"{live.submitted()} {rig.typed} {rig.proofs('PGU-808')} {rig.told()}")
        rig.one_pass()
        check(live.submitted() == [notice] and rig.typed == [notice] and rig.told() == 0,
              f"and once the composer reads again it is finished, typed once: {live.submitted()} {rig.typed}")
        rig.finish("PGU-808")

    # 7. A real splice: 76, told once, never submitted.
    with pane(splice="Someone typing ") as live:
        rig.route("PGU-807")
        notice = rig.message("PGU-807")
        for _ in range(3):
            rig.one_pass()
        check(live.submitted() == [] and rig.typed == [notice] and "Someone typing " + notice in live.screen()
              and rig.told() == 1,
              f"a real splice is never submitted, and told once: {live.submitted()} {rig.typed} {rig.told()}")
        rig.finish("PGU-807")


def test_directorctl() -> None:
    with tempfile.TemporaryDirectory(prefix="s979.", dir="/tmp") as raw:
        scratch = Path(raw)

        def wrap(name: str, script: str) -> str:
            directory = scratch / name
            directory.mkdir()
            (directory / "tmux").write_text("#!/bin/bash\n" + script + f'exec {shutil.which("tmux")} "$@"\n', encoding="utf-8")
            (directory / "tmux").chmod(0o755)
            return str(directory)

        def run(pane: Pane, *args: str, path: str = "", **env: str) -> subprocess.CompletedProcess:
            full = {**pane.env(hold=True), **env}
            full["PATH"] = f"{path}:{full['PATH']}" if path else full["PATH"]
            return subprocess.run([str(DIRECTORCTL), *args], env=full, capture_output=True, text=True, timeout=60)

        # SYRD-982: the look before the keys reads the composer; every look after them cannot.
        with Pane(scratch) as pane:
            done = run(pane, "send", "pgu-director:0.0", NOTICE,
                       path=unreadable_after_first_look(scratch / "unreadable"))
            check(done.returncode == 77 and pane.submitted() == [] and f"directorctl: typed {NOTICE}" in done.stdout
                  and "has not drawn the whole notice (unknown); Enter not pressed" in done.stderr,
                  f"a composer unreadable after the keys gets no Enter: 77, nothing submitted, and why: "
                  f"{done.returncode} {pane.submitted()} {done.stderr[-200:]}")
        with Pane(scratch, slow="9,0.1") as pane:
            done = run(pane, "send", "pgu-director:0.0", NOTICE)
            check(done.returncode == 77 and pane.submitted() == [] and f"directorctl: typed {NOTICE}" in done.stdout,
                  f"not drawn within the guard: 77, no Enter, and what was typed is said: {done.returncode} {done.stderr[-200:]}")
        # Slow to take Enter, as a CLI slow to draw is: it waits for the composer to empty, pressing nothing more.
        with Pane(scratch, slow="0,0,1.6") as pane:
            done = run(pane, "send", "pgu-director:0.0", NOTICE)
            check(done.returncode == 0 and pane.submitted() == [NOTICE],
                  f"a CLI slow to take Enter: submitted once, and said so: {done.returncode} {pane.submitted()} "
                  f"{done.stderr[-200:]}")
        # The last look before submit: only the text the listener read there.
        with Pane(scratch) as pane:
            pane.type(NOTICE + DRAFT)
            done = run(pane, "submit", "pgu-director:0.0", DIRECTORCTL_SUBMIT_ONLY=NOTICE)
            check(done.returncode == 75 and pane.submitted() == [],
                  f"submit refuses a composer that holds more than the notice: {done.returncode} {pane.submitted()}")
            pane.clear()
            pane.type(NOTICE)
            done = run(pane, "submit", "pgu-director:0.0", DIRECTORCTL_SUBMIT_ONLY=NOTICE)
            check(done.returncode == 0 and pane.submitted() == [NOTICE], f"and presses it on the notice alone: {done.returncode}")
        # A screen slow to change after Enter: the composer is empty, so the notice went in. (The joined capture, which
        # the transition check compares, answers as it did before Enter.)
        stale = scratch / "stale.txt"
        path = wrap("stale-screen", f'if [ "$1 $2 $3" = "capture-pane -p -J" ]; then [ -s {stale} ] || '
                                    f'{shutil.which("tmux")} "$@" > {stale}; cat {stale}; exit 0; fi\n')
        with Pane(scratch) as pane:
            done = run(pane, "send", "pgu-director:0.0", NOTICE, path=path)
            check(done.returncode == 0 and pane.submitted() == [NOTICE],
                  f"a notice that left its composer is submitted, however late the screen says so: {done.returncode} "
                  f"{pane.submitted()} {done.stderr[-200:]}")
        # Read apart, a notice drawn between the two reads is cut at the old cursor: one tmux command reads both.
        log = scratch / "argv.log"
        path = wrap("log-argv", f'printf "%s\\n" "$*" >> {log}\n')
        with Pane(scratch) as pane:
            run(pane, "send", "pgu-director:0.0", NOTICE, path=path)
        reads = [line for line in log.read_text(encoding="utf-8").splitlines() if "cursor_x" in line]
        check(len(reads) >= 2 and all("capture-pane" in line for line in reads),
              f"the cursor and the screen are read in one tmux command: {reads}")


def test_the_rules() -> None:
    long = "SYRD-979 -- a notice that wraps over three rows of a narrow pane, and then says something more at its end"
    for shown, want in ((long[:40], True), (long[60:], True), (long[:30] + "\n" + long[70:], True), (long, True),
                        ("a person " + long[:40], False), (long[:40] + " a person", False),
                        (long[70:] + "\n" + long[:30], False)):
        check(pane_composer.part_of(shown, long) is want, f"pieces of the notice, in order: {want} for {shown!r}")
    with tempfile.TemporaryDirectory(prefix="s979.", dir="/tmp") as raw:
        staged = Path(raw) / "directorctl_payload.Ab12Cd.txt"
        message = "PGU-9 -- " + "a staged notice " * 20
        pointer = f"please read {staged} ({' '.join(message.split())[:120].strip()})"
        check(not delivery_proof.holds_notice(pointer, message), "a pointer whose file is gone is not finished")
        staged.write_text(message, encoding="utf-8")
        check(delivery_proof.holds_notice(pointer, message) and not delivery_proof.holds_notice(pointer + " x", message)
              and not delivery_proof.holds_notice(pointer, "PGU-10 -- another notice " * 9)
              and not delivery_proof.holds_notice("", message) and not delivery_proof.holds_notice(message[:80], message),
              "a pointer to this notice's own file, and nothing else, is this notice")
        shortened = " ".join(message.split())[:197] + "..."
        check(delivery_proof.holds_notice(shortened, message), "the Director's shortened form is this notice too")


def main() -> int:
    if shutil.which("tmux") is None:
        raise SystemExit("slow_composer_delivery_test needs tmux")
    from temporary_cluster import temporary_cluster

    test_the_rules()
    test_directorctl()
    with temporary_cluster(prefix="s979", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="s979.", dir="/tmp") as raw:
        rig = Rig(cluster, Path(raw))
        try:
            test_the_listener(rig)
        finally:
            rig.server.shutdown()
            rig.server.server_close()
    print(f"slow_composer_delivery_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
