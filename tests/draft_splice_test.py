#!/usr/bin/env python3
"""SYRD-944: a board notice is never typed into a composer holding someone's half-written message.

sapi (2026-11-28): "One of the two arrived spliced into the middle of a User message in the Director's pane, so the
User's request was unreadable until they resent it." Measured with Claude Code 2.1.332 offline: directorctl, run as the
listener runs it, said "director still appears to be typing after 0 attempts; delivering anyway" and submitted
`please look at the deploy beforeSYRD-1 -- ...` as one message.

Here, on a private tmux server whose pane draws a composer as Claude Code does (tests/fixtures/syrd944_composer.py,
which records what is submitted), with the real directorctl and the listener's real dispatch:
* the reader both sides use (pane_composer.verdict): empty, a draft, the typed notice alone, the notice with a draft;
* directorctl under DIRECTORCTL_HOLD_DRAFT=1: a draft is never typed into (75, nothing typed); a draft begun under the
  notice's keys is never submitted (76, no Enter); an empty composer is delivered as before; without the flag, as before;
* the listener: a pane holding a draft gets no notice, and the notice is delivered once the draft is gone; directorctl's
  75 holds; its 76 holds and tells the Director, once (note_draft_splice, on a real board); the sender sets the flag.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from scripts.ticket_board import notification_dispatch as nd  # noqa: E402
from scripts.ticket_board import pane_composer  # noqa: E402
from tmux_socket_cleanup import (end_isolated_tmux_server, isolated_tmux_socket_path,  # noqa: E402
                                 own_isolated_tmux_server, run_isolated_tmux)
import fixture_processes  # noqa: E402
from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()  # here: the run's owner starts processes before main() does (SYRD-1270)

CHECKS = 0
NOTICE = "SYRD-1 -- a board notice entered Implementation"
DRAFT = "please look at the deploy before"
LONG_NOTICE = ("SYRD-2 -- a role's notice, long enough to be staged: " + "the ticket's whole summary goes on " * 8).strip()
COMPOSER = ROOT / "tests" / "fixtures" / "syrd944_composer.py"
DIRECTORCTL = ROOT / "scripts" / "directorctl"
TARGET = "pgu-director:0.0"


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


class Pane:
    """A private tmux server whose pgu-director pane runs the stand-in composer."""

    def __init__(self, scratch: Path, splice: str = "", command: str = "", session: str = "pgu-director",
                 width: int = 120, slow: str = "") -> None:
        self.scratch, self.splice, self.command, self.slow = scratch, splice, command, slow
        self.session, self.width = session, width  # SYRD-957: a role's pane, wide enough for a staged pointer
        self.pane = f"={session}:0.0"
        self.tmpdir = scratch / f"tmp-{time.monotonic_ns()}"  # where directorctl stages, to count what it leaves
        self.tmpdir.mkdir()
        self.submitted_path = scratch / f"submitted-{time.monotonic_ns()}.txt"
        self.server = own_isolated_tmux_server(f"syrd944-{os.getpid()}-{time.monotonic_ns() % 100000}")

    def __enter__(self) -> "Pane":
        command = self.command or (f"{sys.executable} -I {COMPOSER} {self.submitted_path} "
                                   f"{json.dumps(self.splice) if self.splice or self.slow else ''} {self.slow}")
        run_isolated_tmux(self.server, ["-f", "/dev/null", "new-session", "-d", "-s", self.session, "-x", str(self.width),
                                        "-y", "20", command], check=True, timeout=10)
        if not self.command:
            self.wait_for("Stand-in composer")
        else:
            time.sleep(0.5)
        return self

    def __exit__(self, *_exc) -> None:
        end_isolated_tmux_server(self.server)

    def tmux(self, *args: str) -> subprocess.CompletedProcess:
        return run_isolated_tmux(self.server, list(args), capture_output=True, text=True, timeout=10)

    def screen(self) -> str:
        return self.tmux("capture-pane", "-p", "-t", self.pane).stdout

    def wait_for(self, text: str, wait: float = 5.0) -> bool:
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if text in self.screen():
                return True
            time.sleep(0.05)
        return False

    def type(self, text: str) -> None:
        self.tmux("send-keys", "-t", self.pane, "-l", text)
        self.wait_for(text)

    def clear(self) -> None:
        self.tmux("send-keys", "-t", self.pane, "C-u")
        time.sleep(0.2)

    def submitted(self) -> list[str]:
        time.sleep(0.3)
        return self.submitted_path.read_text(encoding="utf-8").splitlines() if self.submitted_path.exists() else []

    def env(self, *, hold: bool) -> dict[str, str]:
        socket = isolated_tmux_socket_path(self.server)
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.scratch), "LANG": "C.UTF-8", "TMUX": f"{socket},0,0",
               "TICKET_BOARD_PROJECT": "pgu", "DIRECTORCTL_DIRECTOR_TYPING_MAX_ATTEMPTS": "0",
               "DIRECTORCTL_TICKET_NOTIFICATION_JOURNAL": str(self.scratch / "journal.jsonl")}
        if os.environ.get("TMUX_TMPDIR"):
            env["TMUX_TMPDIR"] = os.environ["TMUX_TMPDIR"]
        if hold:
            env["DIRECTORCTL_HOLD_DRAFT"] = "1"
        env["TMPDIR"] = str(self.tmpdir)
        return env

    def staged(self) -> list[str]:
        return sorted(path.name for path in self.tmpdir.glob("directorctl_payload.*.txt"))

    def send(self, *, hold: bool = True, tool: Path = DIRECTORCTL, refuse: str = "", target: str = TARGET,
             notice: str = NOTICE) -> subprocess.CompletedProcess:
        env = self.env(hold=hold)
        if refuse:  # a tmux that will not say where the cursor is, or captures nothing
            wrap = self.scratch / f"refuse-{refuse}"
            wrap.mkdir(exist_ok=True)
            (wrap / "tmux").write_text(
                "#!/bin/sh\n"
                + ('case "$*" in *cursor_x*) exit 1 ;; esac\n' if refuse == "cursor" else "")
                # The cursor and the screen come in one tmux command (SYRD-979): this one answers the cursor alone.
                + ('case "$*" in *cursor_x*capture-pane*) echo "2 3"; exit 0 ;; *capture-pane*) exit 0 ;; esac\n'
                   if refuse == "capture" else "")
                + f'exec {shutil.which("tmux")} "$@"\n', encoding="utf-8")
            (wrap / "tmux").chmod(0o755)
            env["PATH"] = f"{wrap}:{env['PATH']}"
        return subprocess.run([str(tool), "send", target, notice], env=env, capture_output=True, text=True, timeout=60)

    def gate(self) -> SimpleNamespace:
        """The listener's composer reader, through this server: the runners delivery_proof.read_composer uses."""
        def runner(argv, **kwargs):
            assert argv[0] == "tmux", argv
            return run_isolated_tmux(self.server, argv[1:], **kwargs)
        return SimpleNamespace(cursor_position_runner=runner, capture_pane_runner=runner)


def claude_capture(draft: str) -> tuple[str, int, int]:
    rule = "─" * 60
    lines = ["Claude Code", "", rule, "❯ " + draft, rule, "  ⏵⏵ bypass permissions on"]
    return "\n".join(lines), 2 + len(draft), 3


def test_the_reader_both_sides_use() -> None:
    for draft, typed, want in (("", "", "empty"), (DRAFT, "", "draft"), (NOTICE, NOTICE, "typed"),
                               (DRAFT + NOTICE, NOTICE, "draft"), (NOTICE + " x", NOTICE, "draft"), ("", NOTICE, "empty")):
        capture, x, y = claude_capture(draft)
        got = pane_composer.verdict(capture, x, y, typed)
        check(got == want, f"{draft!r} against {typed!r}: {want}, not {got}")
    long = "word " * 40
    check(pane_composer.holds_only(long[-80:], long) and not pane_composer.holds_only(long[-20:], long),
          "a scrolled composer showing the notice's end, long enough, is the notice alone; a fragment is not")
    check(pane_composer.verdict("", 2, 3) == "unknown" and pane_composer.verdict("x", -1, 0) == "unknown",
          "no capture, or a cursor it cannot place: unknown")


def test_directorctl_never_types_into_a_draft() -> None:
    with tempfile.TemporaryDirectory(prefix="s944.", dir="/tmp") as raw:
        scratch = Path(raw)
        with Pane(scratch) as pane:
            pane.type(DRAFT)
            done = pane.send()
            check(done.returncode == 75 and "nothing typed" in done.stderr,
                  f"a draft in the composer: 75, nothing typed: {done.returncode} {done.stderr[-300:]}")
            check(pane.submitted() == [] and DRAFT in pane.screen() and NOTICE not in pane.screen(),
                  f"nothing submitted, the draft as it was: {pane.submitted()} {pane.screen()!r}")
            pane.clear()
            done = pane.send()
            check(done.returncode == 0 and pane.submitted() == [NOTICE],
                  f"once the draft is gone, the notice is typed and submitted as before: {done.returncode} "
                  f"{pane.submitted()} {done.stderr[-300:]}")
        # A composer it cannot read is never typed into: a tmux that will not place the cursor, or captures nothing.
        with Pane(scratch) as pane:
            for refuse in ("cursor", "capture"):
                done = pane.send(refuse=refuse)
                check(done.returncode == 75 and "nothing typed" in done.stderr and pane.submitted() == []
                      and NOTICE not in pane.screen(),
                      f"an unreadable composer ({refuse}): 75, nothing typed, nothing submitted: {done.returncode} "
                      f"{done.stderr[-300:]} {pane.submitted()}")
            done = pane.send()
            check(done.returncode == 0 and pane.submitted() == [NOTICE], f"read again, the empty composer takes it: "
                                                                           f"{done.returncode} {pane.submitted()}")
        # A blank pane captures as blank rows, nothing typed in it: that is an empty composer, and it takes the notice.
        inbox = scratch / "inbox.txt"
        receiver = scratch / "receiver.sh"
        receiver.write_text('#!/bin/sh\nwhile IFS= read -r line; do printf "%s\\n" "$line" >> ' + str(inbox)
                            + '; printf "received:%s\\n" "$line"; done\n', encoding="utf-8")
        receiver.chmod(0o755)
        with Pane(scratch, command=str(receiver)) as pane:
            done = pane.send()
            time.sleep(0.3)
            check(done.returncode == 0 and NOTICE in (inbox.read_text() if inbox.exists() else ""),
                  f"a blank pane is an empty composer, not an unreadable one: {done.returncode} {done.stderr[-300:]}")
        # A copy installed on its own (install-directorctl) has no reader beside it: a ruled draft still holds it.
        alone = scratch / "alone" / "directorctl"
        subprocess.run(["bash", str(ROOT / "scripts" / "install-directorctl")], check=True, capture_output=True,
                       env={"PATH": "/usr/bin:/bin", "DIRECTORCTL_INSTALL_PATH": str(alone)})
        with Pane(scratch) as pane:
            pane.type(DRAFT)
            done = pane.send(tool=alone)
            check(done.returncode == 75 and pane.submitted() == [],
                  f"a standalone copy holds a ruled draft too: {done.returncode} {done.stderr[-300:]}")
            pane.clear()
            done = pane.send(tool=alone)
            check(done.returncode == 0 and pane.submitted() == [NOTICE],
                  f"and delivers into the empty composer: {done.returncode} {pane.submitted()} {done.stderr[-300:]}")
        with Pane(scratch) as pane:
            pane.type(DRAFT)
            done = pane.send(hold=False)
            check(done.returncode == 0 and pane.submitted() == [DRAFT + NOTICE] and "delivering anyway" in done.stderr,
                  f"without the flag, directorctl does what sapi saw: {pane.submitted()} {done.stderr[-300:]}")


def test_a_staged_notice_to_a_role_pane_holds_too() -> None:
    """SYRD-957: a role's notice over 200 characters goes as `please read <file> (...)`, staged; the hold covers it,
    and a held one leaves no file. (The Director's own notices are shortened, never staged: hence a role's pane.)"""
    role, target = "pgu-main", "pgu-main:0.0"
    long_notice = LONG_NOTICE
    with tempfile.TemporaryDirectory(prefix="s957.", dir="/tmp") as raw:
        with Pane(Path(raw), session=role, width=240) as pane:
            pane.type(DRAFT)
            for attempt in (1, 2):
                done = pane.send(target=target, notice=long_notice)
                check(done.returncode == 75 and "nothing typed" in done.stderr,
                      f"attempt {attempt}: a long notice to a role pane holding a draft: 75, nothing typed: "
                      f"{done.returncode} {done.stderr[-300:]}")
                check(pane.submitted() == [] and DRAFT in pane.screen() and "please read" not in pane.screen(),
                      f"attempt {attempt}: nothing submitted, the draft as it was: {pane.submitted()} {pane.screen()!r}")
                check(pane.staged() == [], f"attempt {attempt}: and no payload file left behind: {pane.staged()}")
            pane.clear()
            done = pane.send(target=target, notice=long_notice)
            sent = pane.submitted()
            check(done.returncode == 0 and len(sent) == 1 and sent[0].startswith(f"please read {pane.tmpdir}/directorctl_payload.")
                  and sent[0].endswith(f"({long_notice[:120]})"),
                  f"once the draft is gone, it is delivered staged, as before: {done.returncode} {sent} "
                  f"{done.stderr[-300:]}")
            staged = pane.staged()
            check(len(staged) == 1 and (pane.tmpdir / staged[0]).read_text(encoding="utf-8") == long_notice
                  and staged[0] in sent[0],
                  f"its file, the one the pointer names, holds the whole notice: {staged}")
        # SYRD-965: a composer that cannot be read holds a staged notice the same way: 75, nothing typed, no file left.
        with Pane(Path(raw), session=role, width=240) as pane:
            for refuse in ("cursor", "capture"):
                done = pane.send(target=target, notice=long_notice, refuse=refuse)
                check(done.returncode == 75 and "nothing typed" in done.stderr and pane.submitted() == []
                      and "please read" not in pane.screen() and pane.staged() == [],
                      f"an unreadable composer ({refuse}), a long notice: 75, nothing typed or submitted, no payload file: "
                      f"{done.returncode} {done.stderr[-200:]} {pane.submitted()} {pane.staged()}")
        # A draft begun under the pointer's keys: 76, no Enter; the pointer is in their composer, so its file stays.
        with Pane(Path(raw), splice="Someone typing ", session=role, width=240) as pane:
            done = pane.send(target=target, notice=long_notice)
            staged = pane.staged()
            check(done.returncode == 76 and "Enter not pressed" in done.stderr and pane.submitted() == []
                  and "Someone typing please read" in pane.screen(),
                  f"a staged notice spliced: 76, nothing submitted, their draft as it is: {done.returncode} "
                  f"{pane.submitted()} {done.stderr[-300:]}")
            check(len(staged) == 1 and staged[0] in pane.screen().replace("\n", ""),
                  f"and the file its pointer names, in their composer, is kept: {staged}")


def test_directorctl_never_submits_a_draft_begun_under_its_keys() -> None:
    with tempfile.TemporaryDirectory(prefix="s944.", dir="/tmp") as raw:
        with Pane(Path(raw), splice="Someone typing ") as pane:
            done = pane.send()
            check(done.returncode == 76 and "Enter not pressed" in done.stderr,
                  f"text arriving with the notice's keys: 76, no Enter: {done.returncode} {done.stderr[-300:]}")
            check(pane.submitted() == [] and "Someone typing " + NOTICE in pane.screen(),
                  f"nothing submitted; their draft is left as it is, the notice's words in it: {pane.submitted()} "
                  f"{pane.screen()!r}")


class Ledger:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.logger = SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None)

    def trace(self, conn, **fields):
        self.calls.append(("trace", fields["event"], fields.get("detail", {}).get("phase")))

    def requeue(self, conn, notification_id, attempts, error, **_k):
        self.calls.append(("requeue", error))

    def __getattr__(self, name):
        return lambda *a, **k: self.calls.append((name,))


class Conn:
    def __init__(self) -> None:
        self.sql: list[tuple] = []

    def execute(self, sql, params=()):
        self.sql.append((sql, params))
        return SimpleNamespace(fetchone=lambda: None)


def dispatch(gate, sender, ledger) -> nd.NotificationDispatch:
    holder = SimpleNamespace(is_working=lambda _t: False)
    holder.gate = gate
    bound = type("G", (), {"is_working": lambda self, _t: False})()
    bound.cursor_position_runner, bound.capture_pane_runner = gate.cursor_position_runner, gate.capture_pane_runner
    return nd.NotificationDispatch(
        logger=ledger.logger, ledger=ledger, sender=lambda: sender, activity_gate=lambda: bound.is_working,
        submission_witness=lambda: (lambda target, since: True), wall_clock=time.time, monotonic=time.monotonic,
        sleeper=lambda _s: None, submission_confirm_seconds=lambda: 1.0, submission_poll_seconds=lambda: 0.1)


def send(d: nd.NotificationDispatch, conn: Conn) -> bool:
    return d.send(conn, notification_id=7, ticket_id="PGU-1", target_role="director", kind="transition", target=TARGET,
                  message=NOTICE, payload="{}", attempts=0, pane_busy=False,
                  activity_trace=__import__("scripts.ticket_board.notify_listener", fromlist=["x"]).ActivityTrace(
                      False, "hook_idle"),
                  composer_before=nd.ComposerSnapshot(True))


def test_the_listener_holds_a_draft_and_delivers_after_it() -> None:
    with tempfile.TemporaryDirectory(prefix="s944.", dir="/tmp") as raw:
        with Pane(Path(raw)) as pane:
            calls: list[str] = []
            real = nd.DirectorctlSender(str(DIRECTORCTL))

            def sender(target, message):
                calls.append(message)
                with mock.patch.dict(os.environ, pane.env(hold=False), clear=True):
                    return real(target, message)

            ledger, conn = Ledger(), Conn()
            d = dispatch(pane.gate(), sender, ledger)
            pane.type(DRAFT)
            check(send(d, conn) is False and calls == [] and pane.submitted() == [] and DRAFT in pane.screen(),
                  f"a pane holding a draft receives no notice: nothing handed to directorctl: {calls} {pane.submitted()}")
            check(("trace", "gate_defer", "send_check") in ledger.calls and ("requeue", "pane busy") in ledger.calls,
                  f"it waits as for an active pane: {ledger.calls}")
            pane.clear()
            ledger.calls.clear()
            delivered = send(d, conn)
            check(calls == [NOTICE] and pane.submitted() == [NOTICE] and ("requeue", "pane busy") not in ledger.calls,
                  f"the draft gone, the notice is delivered, through the real directorctl with the listener's flag: "
                  f"{delivered} {calls} {pane.submitted()} {ledger.calls}")


def test_the_listener_on_directorctls_answers() -> None:
    gate = SimpleNamespace(cursor_position_runner=lambda *a, **k: SimpleNamespace(stdout="2 3"),
                           capture_pane_runner=lambda *a, **k: SimpleNamespace(stdout=claude_capture("")[0]))
    for code, event, phase, told in ((75, "gate_defer", "directorctl_check", False),
                                     (76, "draft_spliced", "draft_spliced", True)):
        def sender(target, message, code=code):
            raise subprocess.CalledProcessError(code, ["directorctl"], output="", stderr="")
        ledger, conn = Ledger(), Conn()
        check(send(dispatch(gate, sender, ledger), conn) is False, f"{code}: not delivered")
        notes = [params for sql, params in conn.sql if "note_draft_splice" in sql]
        check(("trace", event, phase) in ledger.calls and ("requeue", "pane busy") in ledger.calls
              and notes == ([(7, TARGET)] if told else []),
              f"{code}: held as for an active pane{', and the Director told, naming the pane' if told else ''}: "
              f"{ledger.calls} {notes}")
    seen: dict[str, str] = {}

    def run(argv, **kwargs):
        seen.update(kwargs["env"])
        return SimpleNamespace(stdout="", returncode=0)
    with mock.patch.object(nd.subprocess, "run", run):
        nd.DirectorctlSender("/bin/true")("t", "m")
    check(seen.get("DIRECTORCTL_HOLD_DRAFT") == "1", f"the listener's sender asks directorctl to hold drafts: {seen}")
    from scripts.ticket_board import notify_listener
    check(nd.DRAFT_HOLD_ERROR == notify_listener.PANE_BUSY_REQUEUE_ERROR,
          "a notice a draft holds waits exactly as one an active pane holds")


def test_the_director_is_told_once_on_a_real_board() -> None:
    import ticket_board_write_api_test as fixture
    from temporary_cluster import temporary_cluster
    import user_review_serial_release_test as urs

    with temporary_cluster(prefix="syrd944-", shutdown="immediate") as cluster:
        admin = urs.build_board(fixture, cluster, ROOT, "board")
        board = urs.Board(fixture, cluster, admin, "board", "a")
        try:
            board.app.apply_workflow(urs.workflow(ROOT), expected_revision=0, dry_run=False, caller_role="director")
            fixture.seed_postgres_ticket(admin, "PGU-1", title="PGU-1", state="in_progress", assignee="main",
                                         commit_exempt=True)
            board.one_pass()
            board.sql("DELETE FROM ticket_board.ticket_notification_queue;")
            nid = board.sql("SELECT ticket_board.enqueue_notification('PGU-1', 'transition', 'main', 'PGU-1 for main', "
                            "'{}'::jsonb, 'syrd944-probe');")
            first = board.sql(f"SELECT ticket_board.note_draft_splice({nid}, 'pgu-main:0.0');", board.listener_url)
            again = board.sql(f"SELECT ticket_board.note_draft_splice({nid}, 'pgu-main:0.0');", board.listener_url)
            rows = json.loads(board.sql(
                "SELECT coalesce(json_agg(json_build_object('role', target_role, 'message', message, 'kind', "
                "payload->>'kind')), '[]') FROM ticket_board.ticket_notification_queue WHERE dedupe_key LIKE "
                "'draft_splice:%';"))
            check(first == "t" and again == "f" and len(rows) == 1 and rows[0]["role"] == "director"
                  and rows[0]["kind"] == "draft_splice" and "pgu-main:0.0" in rows[0]["message"]
                  and "main" in rows[0]["message"] and "PGU-1" in rows[0]["message"],
                  f"one Director notice, naming the pane, the role and the ticket; a second splice of it says nothing "
                  f"more: {first} {again} {rows}")
            service = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
            try:
                refused = board.sql(f"SELECT ticket_board.note_draft_splice({nid}, 'x');", service)
            except Exception as exc:  # noqa: BLE001 - the refusal is the answer
                refused = str(exc)
            check("permission denied" in refused or "listener" in refused,
                  f"only the listener may write it: {refused[-200:]}")
            board.sql(f"DELETE FROM ticket_board.ticket_notification_queue WHERE id = {nid};")
            sent = [m for t, m in board.one_pass() if t == "pgu-director:0.0" and "half-written" in m]
            check(len(sent) == 1, f"and the Director's pane is handed it, though the ticket is main's: {sent} "
                                  f"{board.sent[-3:]}")
        finally:
            board.close()


def main() -> int:
    if shutil.which("tmux") is None:
        raise SystemExit("draft_splice_test needs tmux")
    for test in (test_the_reader_both_sides_use, test_directorctl_never_types_into_a_draft,
                 test_directorctl_never_submits_a_draft_begun_under_its_keys,
                 test_a_staged_notice_to_a_role_pane_holds_too,  # SYRD-957
                 test_the_listener_holds_a_draft_and_delivers_after_it, test_the_listener_on_directorctls_answers,
                 test_the_director_is_told_once_on_a_real_board):
        test()
    print(f"draft_splice_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
