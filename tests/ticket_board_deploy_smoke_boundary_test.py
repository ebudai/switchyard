#!/usr/bin/env python3
"""SYRD-136: the deploy smoke must claim from a process no pane owns.

The check has always said "the deploy process is outside every registered
launcher pane". Under Polkit that is false: a deployment authorized from a
registered role pane is a descendant of it, the board resolves the probe as
that role and answers 200 -- correctly -- and the check read its own ancestry
as an authority failure and rolled a good release back. SYRD-134 journal
attempt 0008 is that, on a live host.

These cases run from this suite's own process, which on a Switchyard host is
itself inside a role pane. That is the point: the condition that produced the
false positive is the condition the tests run under, so a probe that claims
from its own ancestry fails them.

SYRD-932: a child subreaper above the deployment -- `switchyard-bounded`, a
role CLI's tool runner -- adopts the orphan back inside the pane, and the
check could never be made (sapi's deploy-release, attempt 0103). Run here
under a subreaper of the test's own, the claim is made by the account's
manager instead: a stand-in for it, outside every pane, runs what
`systemd-run` is handed. When the manager cannot run it, runs it inside a
pane, or prints a line and fails, the check fails and names both reasons.

SYRD-939: the suite runs under `switchyard-bounded` too. Its stand-in manager
is orphaned, and when a subreaper above the suite adopts it back inside the
pane, it is started as a unit of the account's user manager instead; when
neither is outside every pane, the suite stops with one line saying why. The
plain-route cases run their probe from that stand-in, so no subreaper is
above it wherever the suite runs: the orphan's answer is final (a 200 or a 500
is never retried through the manager), and with no subreaper the orphan, not
the manager, makes the claim.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "scripts" / "ticket-board-socket-smoke"
sys.path.insert(0, str(ROOT / "scripts"))
from ticket_board.peer_identity import session_identity  # noqa: E402

# The probe is a program, but its two decisions are functions so they can be
# asked directly -- the fail-closed branches are the ones a live host will not
# reproduce on demand.
import importlib.machinery  # noqa: E402
import importlib.util  # noqa: E402

_loader = importlib.machinery.SourceFileLoader("ticket_board_socket_smoke", str(ROOT / "scripts" / "ticket-board-socket-smoke"))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
probe_module = importlib.util.module_from_spec(_spec)
_loader.exec_module(probe_module)

CHECKS = 0


def check(condition: bool, message: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {message}")
    CHECKS += 1
    print(f"  ok  {message}")


class Board:
    """Just enough board to answer the two requests the probe makes.

    It records the pid on the other end of the claim, which is the whole
    question: the probe is supposed to be asking from somewhere no pane owns.
    """

    def __init__(self, socket_path: Path, *, claim_status: bytes, later_status: bytes | None = None) -> None:
        self.claim_status = claim_status
        #: What every claim after the first is answered (SYRD-939): a retry that asks again gets a different answer.
        self.later_status = claim_status if later_status is None else later_status
        self.claims = 0
        self.claim_peer_pid: int | None = None
        self.claim_peer_pane = "not asked"
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(socket_path))
        self.server.listen(8)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while not self.stop.is_set():
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            with conn:
                raw = conn.recv(8192)
                if raw.startswith(b"POST /api/register-caller"):
                    import struct

                    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                    self.claim_peer_pid = struct.unpack("3i", creds)[0]
                    # Resolved here, while the peer is still alive and still
                    # connected -- which is exactly when the real board asks.
                    self.claim_peer_pane = session_identity(self.claim_peer_pid)
                    self.claims += 1
                    conn.sendall(self.claim_status if self.claims == 1 else self.later_status)
                else:
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")

    def close(self) -> None:
        self.stop.set()
        try:
            self.server.close()
        except OSError:
            pass
        self.thread.join(timeout=2)


def run_probe(socket_path: Path, release_root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(PROBE), str(socket_path), "10", str(release_root)],
        text=True, capture_output=True,
    )


#: The probe as a deployment under a child subreaper runs it (SYRD-932): the attribute survives exec, so the probe is
#: its own subreaper here and adopts its own orphan, as `switchyard-bounded` adopted sapi's.
SUBREAPER = ("import ctypes, os, sys\n"
             "assert ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) == 0\n"
             "os.execv(sys.executable, [sys.executable] + sys.argv[1:])\n")

#: A stand-in for the account's manager: outside every pane, as a user manager is. It runs each command it is sent,
#: each in a thread of its own, and answers its exit status and output; it ends itself when idle. Started orphaned, or
#: with `--foreground` as a unit of the real user manager when a subreaper above this suite adopts the orphan (SYRD-939).
MANAGER = """
import json, os, socket, subprocess, sys, threading
path = sys.argv[1]
if sys.argv[2:] != ["--foreground"]:
    if os.fork():
        os._exit(0)
    os.setsid()
    if os.fork():
        os._exit(0)
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(path)
server.listen(8)
server.settimeout(300)  # a guard against a suite that never stops it, not a budget
open(path + ".pid", "w").write(str(os.getpid()))

def serve(conn):
    with conn:
        request = json.loads(conn.makefile("rb").readline())
        argv, env = (request["argv"], request["env"]) if isinstance(request, dict) else (request, None)
        done = subprocess.run(argv, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        conn.sendall(json.dumps([done.returncode, done.stdout, done.stderr]).encode() + b"\\n")

while True:
    try:
        conn, _ = server.accept()
    except socket.timeout:
        break
    if conn.recv(6, socket.MSG_PEEK | socket.MSG_WAITALL) == b'"stop"':
        break
    threading.Thread(target=serve, args=(conn,), daemon=True).start()
"""

#: `systemd-run` as the probe finds it on PATH. It records its argv, then does what `mode` beside it says: hand the
#: command to the manager (`manager`), run it itself inside the probe's pane (`inside`), or fail as a missing bus does.
SYSTEMD_RUN = """#!{python}
import json, os, socket, sys
here = os.path.dirname(os.path.abspath(__file__))
open(os.path.join(here, "argv.json"), "w").write(json.dumps(sys.argv[1:]))
command = sys.argv[sys.argv.index("--") + 1:]
mode = open(os.path.join(here, "mode")).read().strip()
if mode == "fail":
    sys.stderr.write("Failed to connect to user scope bus via local transport: No such file or directory\\n")
    sys.exit(1)
if mode == "printfail":  # a line on stdout, then a failure: the line is not the claim's answer (SYRD-939)
    sys.stdout.write("HTTP/1.1 403 Forbidden\\n")
    sys.stderr.write("Job for run-u7.service failed\\n")
    sys.exit(1)
if mode == "inside":
    os.execv(command[0], command)
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
    conn.connect(os.path.join(here, "manager.sock"))
    conn.sendall(json.dumps(command).encode() + b"\\n")
    code, out, err = json.loads(conn.makefile("rb").readline())
sys.stdout.write(out)
sys.stderr.write(err)
sys.exit(code)
"""


class CannotLeaveThePane(Exception):
    """Neither an orphan nor the real user manager put the stand-in manager outside every pane."""


class Manager:
    """The stand-in manager and the `systemd-run` that reaches it, in `directory`.

    Outside every pane, wherever this suite runs. Orphaned first; under a child subreaper -- `switchyard-bounded`,
    the wrapper roles are told to run tests in -- the orphan is adopted back inside the pane (this suite's own subject,
    SYRD-939), and the stand-in is started as a unit of the account's real user manager instead."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.socket = directory / "manager.sock"
        (directory / "manager.py").write_text(MANAGER)
        tool = directory / "systemd-run"
        tool.write_text(SYSTEMD_RUN.format(python=sys.executable))
        tool.chmod(0o755)
        self.mode("manager")
        subprocess.run([sys.executable, str(directory / "manager.py"), str(self.socket)], check=True)
        self.pid = self._started()
        self.route = "orphaned"
        if session_identity(self.pid) is not None:
            self.stop()
            for leftover in (self.socket, Path(str(self.socket) + ".pid")):
                leftover.unlink(missing_ok=True)
            runtime = f"/run/user/{os.getuid()}"
            started = subprocess.run(
                ["systemd-run", "--user", "--collect", "--quiet", "--service-type=exec",
                 "--property=RuntimeMaxSec=900", "--", sys.executable, "-I", "-B", str(directory / "manager.py"),
                 str(self.socket), "--foreground"],
                env={"PATH": "/usr/bin:/bin", "XDG_RUNTIME_DIR": runtime,
                     "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus"},
                capture_output=True, text=True, stdin=subprocess.DEVNULL)
            if started.returncode != 0:
                raise CannotLeaveThePane(
                    "run this suite outside switchyard-bounded, or where the account's user manager answers: it needs "
                    "a process outside every pane, a child subreaper above it adopts its orphans, and systemd-run "
                    f"--user exited {started.returncode}: {(started.stderr or started.stdout).strip()[-300:]}")
            self.pid = self._started()
            self.route = "a unit of the user manager"
            if session_identity(self.pid) is not None:
                self.stop()
                raise CannotLeaveThePane("the user manager's unit is inside a pane too, so nothing here is outside "
                                         "every pane")
        print(f"  ..  the stand-in manager {self.pid} is {self.route}")

    def _started(self) -> int:
        pid_file = Path(str(self.socket) + ".pid")
        for _ in range(1000):
            if pid_file.exists() and pid_file.read_text():
                break
            threading.Event().wait(0.01)
        return int(pid_file.read_text())

    def mode(self, mode: str) -> None:
        (self.directory / "mode").write_text(mode)

    def argv(self) -> list[str]:
        import json
        path = self.directory / "argv.json"
        return json.loads(path.read_text()) if path.exists() else []

    def forget(self) -> None:
        """Forget the last `systemd-run` call, so the next run shows whether the manager was asked at all."""
        (self.directory / "argv.json").unlink(missing_ok=True)

    def run(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        """`argv` run by the stand-in, outside every pane, with the stand-in `systemd-run` first on PATH: a deployment
        no subreaper is above, wherever this suite itself runs."""
        import json
        env = {"PATH": f"{self.directory}:/usr/bin:/bin", "LANG": "C.UTF-8"}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.connect(str(self.socket))
            conn.sendall(json.dumps({"argv": argv, "env": env}).encode() + b"\n")
            code, out, err = json.loads(conn.makefile("rb").readline())
        return subprocess.CompletedProcess(argv, code, out, err)

    def stop(self) -> None:
        import json
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.connect(str(self.socket))
                conn.sendall(json.dumps("stop").encode() + b"\n")
        except OSError:
            pass


def run_probe_under_subreaper(socket_path: Path, release_root: Path, tools: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PATH": f"{tools}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    return subprocess.run(
        [sys.executable, "-c", SUBREAPER, str(PROBE), str(socket_path), "10", str(release_root)],
        text=True, capture_output=True, env=env,
    )


def test_an_orphan_adopted_inside_the_pane_is_claimed_for_by_the_manager() -> None:
    """SYRD-932, sapi attempt 0103: the orphan is adopted inside the pane; the account's manager makes the claim."""
    with tempfile.TemporaryDirectory(dir="/tmp") as raw:
        tools = Path(raw)
        manager = Manager(tools)
        path = tools / "board.sock"
        board = Board(path, claim_status=b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        try:
            check(session_identity(manager.pid) is None,
                  f"the stand-in manager ({manager.pid}) is outside every pane, as the account's manager is")
            result = run_probe_under_subreaper(path, ROOT, tools)
            check(result.returncode == 0, f"under a subreaper, a refused claim passes the check: {result.stderr.strip()}")
            check("a transient unit of this account's own systemd manager, because an orphan of this process was "
                  "adopted inside the pane (still-owned under" in result.stdout,
                  f"and says the manager made the claim because the orphan was adopted, naming by whom: {result.stdout}")
            check(board.claim_peer_pid is not None and board.claim_peer_pane is None,
                  f"the board saw the claim from a process no pane is above ({board.claim_peer_pane!r})")
            argv = manager.argv()
            command = argv[argv.index("--") + 1:] if "--" in argv else []
            check(command[:1] == [sys.executable] and command[3:5] == [str(PROBE), "--claim"]
                  and command[5] == str(path) and command[7] == str(ROOT),
                  f"the manager was handed the probe's own claim, for this socket and release: {argv}")
            for flag in ("--user", "--wait", "--pipe", "--collect"):
                check(flag in argv[:argv.index("--")], f"systemd-run is asked {flag}: {argv}")
        finally:
            board.close()
            manager.stop()


def test_an_orphan_with_no_way_out_of_the_pane_still_fails_and_says_why() -> None:
    """Fix the reach, not the verdict: a manager that cannot run the claim, or runs it in a pane, is no proof."""
    with tempfile.TemporaryDirectory(dir="/tmp") as raw:
        tools = Path(raw)
        manager = Manager(tools)
        path = tools / "board.sock"
        board = Board(path, claim_status=b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        try:
            manager.mode("fail")
            result = run_probe_under_subreaper(path, ROOT, tools)
            check(result.returncode != 0, "a manager that cannot run the claim fails the check")
            check("could not reach a process outside every pane, so the unregistered-claim check was never actually "
                  "made" in result.stderr and "was adopted inside the pane (still-owned under" in result.stderr
                  and "did not run it" in result.stderr and "Failed to connect to user scope bus" in result.stderr,
                  f"and names both reasons, the manager's in its own words: {result.stderr.strip()}")
            manager.mode("printfail")
            result = run_probe_under_subreaper(path, ROOT, tools)
            check(result.returncode != 0 and "could not reach a process outside every pane" in result.stderr
                  and "exited 1 and said:" in result.stderr and "HTTP/1.1 403 Forbidden" in result.stderr,
                  "a systemd-run that prints a line and exits 1 has not answered: the line is in the reason, never "
                  f"judged (SYRD-939, Audit's NORC): {result.stderr.strip()}")
            manager.mode("inside")
            result = run_probe_under_subreaper(path, ROOT, tools)
            check(result.returncode != 0 and "ran it inside a pane too (still-owned under" in result.stderr,
                  f"a claim the manager runs inside a pane is refused there, not made: {result.stderr.strip()}")
            check(board.claim_peer_pid is None, "and no claim was made at all")
        finally:
            board.close()
            manager.stop()


def test_an_orphans_real_answer_is_final() -> None:
    """SYRD-939 (the Director's MASK200): an answer the orphan got is the answer; the manager is never asked again.

    The board grants the first claim and refuses every later one, so a check that retried through the manager would
    turn a broken boundary into a pass. Run from the stand-in manager, so no subreaper is above the probe wherever
    this suite runs."""
    with tempfile.TemporaryDirectory(dir="/tmp") as raw:
        tools = Path(raw)
        manager = Manager(tools)
        try:
            for first, says in ((b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n", "was granted director"),
                                (b"HTTP/1.1 500 Internal Server Error\r\nContent-Length: 0\r\n\r\n",
                                 "neither a grant nor an authorization refusal")):
                path = tools / f"board{len(says)}.sock"
                board = Board(path, claim_status=first,
                              later_status=b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                try:
                    manager.forget()
                    result = manager.run([sys.executable, str(PROBE), str(path), "10", str(ROOT)])
                    check(result.returncode != 0 and says in result.stderr,
                          f"the orphan's {first.split(b' ')[1].decode()} is final and fails the check ({says}): "
                          f"{result.stderr.strip()} {result.stdout.strip()}")
                    check(manager.argv() == [] and board.claims == 1,
                          f"the manager was never asked, and the board saw one claim ({board.claims}): {manager.argv()}")
                finally:
                    board.close()
        finally:
            manager.stop()


def test_with_no_subreaper_the_orphan_makes_the_claim() -> None:
    """SYRD-939 (Audit's ORPHANSKIP): the plain route is the orphan; the manager is a way out, not a dependency."""
    with tempfile.TemporaryDirectory(dir="/tmp") as raw:
        tools = Path(raw)
        manager = Manager(tools)
        path = tools / "board.sock"
        board = Board(path, claim_status=b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        try:
            manager.forget()
            result = manager.run([sys.executable, str(PROBE), str(path), "10", str(ROOT)])
            check(result.returncode == 0
                  and result.stdout.strip().endswith("every pane ancestry: an orphan of this process"),
                  f"with no subreaper above, the pass names the orphan as the claimant: {result.stdout.strip()} "
                  f"{result.stderr.strip()}")
            check(manager.argv() == [] and board.claims == 1 and board.claim_peer_pane is None,
                  f"and the manager was never asked: one claim, from no pane ({manager.argv()}, {board.claims})")
        finally:
            board.close()
            manager.stop()


def test_the_manager_is_the_accounts_own() -> None:
    """The user manager at /run/user/UID for an account, root's system manager for root; never an inherited one."""
    saved = os.environ.get("XDG_RUNTIME_DIR"), os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    real_getuid = probe_module.os.getuid
    try:
        os.environ["XDG_RUNTIME_DIR"] = "/run/user/0"
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/run/user/0/bus"
        probe_module.os.getuid = lambda: 1234
        argv, env = probe_module.manager_command("/s.sock", 7.2, "/r")
        check(argv[1] == "--user" and env["XDG_RUNTIME_DIR"] == "/run/user/1234"
              and env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1234/bus",
              f"an account's claim goes to its own user manager, whatever the environment names: {argv[:2]} {env}")
        check("--property=RuntimeMaxSec=13" in argv and argv[-4:] == ["--claim", "/s.sock", "7.2", "/r"],
              f"the unit ends a little past the claim's time, and carries the socket, time and release: {argv}")
        probe_module.os.getuid = lambda: 0
        argv, env = probe_module.manager_command("/s.sock", 7.2, "/r")
        check("--user" not in argv and "XDG_RUNTIME_DIR" not in env,
              f"root's claim goes to the system manager: {argv[:3]} {env}")
    finally:
        probe_module.os.getuid = real_getuid
        for name, value in zip(("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"), saved):
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def test_the_claim_comes_from_a_process_no_pane_owns() -> None:
    """The regression itself: this test process has pane ancestry; the claim must not."""
    with tempfile.TemporaryDirectory() as raw:
        path = Path(raw) / "board.sock"
        board = Board(path, claim_status=b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        try:
            result = run_probe(path, ROOT)
            check(result.returncode == 0, f"a refused claim passes the check: {result.stderr.strip()}")
            check("refused an unregistered process" in result.stdout, "and says so")
            check(board.claim_peer_pid is not None, "the board saw a claim")
            check(board.claim_peer_pid != os.getpid(),
                  "the claim did not come from this process")
            check(board.claim_peer_pane is None,
                  f"and the board resolved no pane above it ({board.claim_peer_pane!r})")
        finally:
            board.close()


def test_this_suite_runs_under_the_ancestry_that_caused_the_false_positive() -> None:
    """Without this, the case above could pass on a host where nothing has a pane."""
    owned = session_identity(os.getpid())
    check(owned is not None,
          f"this process is inside a pane ({owned}), which is the condition attempt 0008 hit")


def test_a_granted_claim_still_fails_the_deployment() -> None:
    """The check must still catch a board that hands authority to a stranger."""
    with tempfile.TemporaryDirectory() as raw:
        path = Path(raw) / "board.sock"
        board = Board(path, claim_status=b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        try:
            result = run_probe(path, ROOT)
            check(result.returncode != 0, "a granted claim fails the check")
            check("was granted director" in result.stderr, "and names what went wrong")
        finally:
            board.close()


def test_a_boundary_it_cannot_establish_is_a_failure_not_a_pass() -> None:
    """If the probe cannot prove it is unregistered it must refuse, not assume.

    Reached by running a copy of the probe from a directory with no ticket_board
    package beside it -- which is also the real shape of the risk, since the
    probe finds the resolver next to itself in the release it ships in.
    """
    with tempfile.TemporaryDirectory() as raw:
        path = Path(raw) / "board.sock"
        stray = Path(raw) / "stray"
        stray.mkdir()
        copied = stray / PROBE.name
        copied.write_text(PROBE.read_text(), encoding="utf-8")
        board = Board(path, claim_status=b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        try:
            result = subprocess.run(
                [sys.executable, str(copied), str(path), "10", str(stray)],
                text=True, capture_output=True,
            )
            check(result.returncode != 0,
                  "without the board's own resolver the check fails rather than passing")
            check("role-binding check failed" in result.stderr, "and says why")
            check(board.claim_peer_pid is None, "and no claim was made at all")
        finally:
            board.close()


def test_a_board_that_errors_on_the_claim_fails_the_deployment() -> None:
    """End to end, not only through verdict(): a 500 is not a refusal."""
    with tempfile.TemporaryDirectory() as raw:
        path = Path(raw) / "board.sock"
        board = Board(path, claim_status=b"HTTP/1.1 500 Internal Server Error\r\nContent-Length: 0\r\n\r\n")
        try:
            result = run_probe(path, ROOT)
            check(result.returncode != 0, "a board that errors on the claim fails the deployment")
            check("neither a grant nor an authorization refusal" in result.stderr,
                  "and says the boundary was not established")
        finally:
            board.close()


def test_an_unreachable_socket_still_fails() -> None:
    with tempfile.TemporaryDirectory() as raw:
        path = Path(raw) / "absent.sock"
        result = run_probe(path, ROOT)
        check(result.returncode != 0, "an unreachable socket fails the check")
        check("Unix socket verification failed" in result.stderr, "as a reachability failure")


def test_a_process_a_pane_owns_is_refused_as_a_stand_in() -> None:
    """The check the orphan makes, asked from a process that is inside a pane.

    This suite runs under a role pane, so the answer here has to be the refusal.
    Without this the fail-closed path is never exercised at all: on a working
    host the orphan always succeeds, and a mutation that stops checking passes
    every end-to-end case.
    """
    check(probe_module.unregistered_problem() == "still-owned",
          "a process with a pane above it is refused as a stand-in for a stranger")


def test_every_verdict_fails_closed_except_an_actual_refusal() -> None:
    """Only an authorization refusal is evidence. Everything else is a failure.

    "not 200" is not the same as "refused": a 404 says the endpoint is not there
    to refuse anything and a 5xx says the board failed to decide, and a check
    that accepted either reported a broken board as a proven one. Review found
    exactly that, on the version this replaces.
    """
    for answer in ("still-owned", "still-owned under 12 (python3)", "unreachable no manager", "",
                   "claim-failed connection reset",
                   "resolver-unavailable no module", "HTTP/1.1 200 OK",
                   "HTTP/1.1 400 Bad Request", "HTTP/1.1 404 Not Found",
                   "HTTP/1.1 418 I'm a teapot", "HTTP/1.1 429 Too Many Requests",
                   "HTTP/1.1 500 Internal Server Error", "HTTP/1.1 502 Bad Gateway",
                   "HTTP/1.1 503 Service Unavailable", "garbage", "HTTP/1.1 notanumber"):
        status, _stream, message = probe_module.verdict(answer)
        check(status != 0, f"{answer!r} is a failure, not a pass: {message[:70]}")
    # Each failure says which failure it is. "still-owned" reaching the
    # operator as "not an HTTP status line" would be true and useless: the
    # thing they have to know is that the boundary was never established.
    _status, _stream, message = probe_module.verdict("still-owned")
    check("never actually made" in message,
          "an unestablished boundary says so, rather than blaming the answer")
    _status, _stream, message = probe_module.verdict("unreachable the orphan was adopted; no manager")
    check("never actually made: the orphan was adopted; no manager" in message,
          "an unreachable stranger says so too, with both reasons (SYRD-932)")
    _status, _stream, message = probe_module.verdict("HTTP/1.1 500 Internal Server Error")
    check("neither a grant nor an authorization refusal" in message,
          "and an unexpected status says that instead")
    # These two fail either way -- each guard is caught by the next -- so the
    # only thing distinguishing them is what the operator is told. That is
    # worth pinning: a diagnosis that names the wrong cause sends the next
    # person to the wrong place.
    _status, _stream, message = probe_module.verdict("")
    check("no answer" in message, "no answer at all is reported as no answer")
    _status, _stream, message = probe_module.verdict("garbage")
    check("not an HTTP status line" in message,
          "and something that is not a status line is reported as that")

    for answer in ("HTTP/1.1 403 Forbidden", "HTTP/1.1 401 Unauthorized"):
        status, _stream, message = probe_module.verdict(answer)
        check(status == 0, f"{answer!r} is the one kind of answer that passes")
        check("refused an unregistered process" in message, "and it says what was proved")
    _status, _stream, message = probe_module.verdict("HTTP/1.1 403 Forbidden", "the manager")
    check(message.endswith(": the manager"), f"and which process made the claim (SYRD-932): {message}")


def main() -> int:
    tests = [value for name, value in sorted(globals().items())
             if name.startswith("test_") and callable(value)]
    for test in tests:
        print(test.__name__)
        try:
            test()
        except CannotLeaveThePane as exc:
            print(f"ticket_board_deploy_smoke_boundary_test: STOPPED, not run to the end: {exc}")
            return 2
    print(f"ticket_board_deploy_smoke_boundary_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
