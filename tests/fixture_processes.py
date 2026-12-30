#!/usr/bin/env python3
"""Fixture processes that cannot outlive their test (SYRD-681).

SYRD-616's suites start a fake tmux server, providers that run "tool" commands each in a session of its own, and an
app-server daemon each provider starts in a session of its own. A session of its own is the point -- it is what the
board must cope with -- and it is also why nothing reached them: a timeout's TERM to the test's process group missed
them, the default TERM ended the test without its `finally`, and the daemon was never tracked at all. On 2026-10-25 a
`while :; do :; done # stale-616` ran for 25 hours, reparented into the user session.

`owned()` gives a test run four boundaries, every one by process identity -- pid AND start time, signalled through a
pidfd -- never by command name:

* **Signals.** While a run is owned, SIGTERM, SIGINT and SIGHUP end what runs under the test (TERM, then KILL) and raise
  SystemExit in the main thread, so a timeout, an interrupt or a closed session runs every `finally` -- this module's
  cleanup among them -- without a pool or a join first waiting out its cases. From the signal on, no other thread
  starts a process: a pool's queued cases are refused, not run. The cleanup itself is not
  re-entrant: once it begins, a further signal is recorded and honoured after it, never raised into it, and the
  guardian is retired only once the run's sentinel is empty.
* **The parent's death.** Each fixture process is started with PR_SET_PDEATHSIG (SIGKILL) against the process that
  started it (`DIE_WITH_PARENT` in fixture scripts, `preexec()` for the test's own), so the kernel ends the chain
  when its parent dies, even when the test itself is SIGKILLed and runs nothing.
* **The run's mark.** Every process the run starts inherits `RUN_ENV=<run id>`. A unique id per run, so another run's
  processes, or anything else with the same command line, never match. Cleanup finds every process carrying it -- a
  tool command's own children too -- and records its identity in the run's ledger.
* **A guardian.** A small process in a session of its own waits for the test process to end, by pidfd, then stops
  whatever still carries the mark, and exits. It is what cleans up after a test that was SIGKILLed.

At the end, `sentinel()` answers which recorded identities -- and which marked processes -- are still alive.
"""

from __future__ import annotations

import contextlib
import _io
import functools
import os
import posix
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

RUN_ENV = "SWITCHYARD_TEST_FIXTURE_RUN"
LEDGER_ENV = "SWITCHYARD_TEST_FIXTURE_LEDGER"
STOP_GRACE_SECONDS = 2.0
#: The last word of a guardian's command line, by which another run's sweep knows it and leaves it.
GUARDIAN_NAME = "syrd-fixture-guardian"
#: The run `owned()` is in, for a suite's own Popen calls; None outside one.
current: "Run | None" = None

#: For fixture scripts: die with the process that started this one, checked against it, so a parent already gone
#: when this starts is not missed. Paste at the top of a `python -c` script; call `die_with_parent(os.getppid())`
#: first, and pass `preexec_fn=child_dies_with_me()` to each child it starts.
DIE_WITH_PARENT = """
import ctypes as _ct, os as _os, signal as _sg
def die_with_parent(parent):
    _ct.CDLL(None, use_errno=True).prctl(1, int(_sg.SIGKILL), 0, 0, 0)  # PR_SET_PDEATHSIG
    if _os.getppid() != parent:
        _os._exit(1)
def child_dies_with_me():
    me = _os.getpid()
    return lambda: die_with_parent(me)
"""

#: SYRD-616's fake tmux server: a process named `tmux: server` whose children are the panes, each in a session of
#: its own, as tmux starts them. It and its panes die with their parent.
TMUX_SERVER = DIE_WITH_PARENT + """
import json, os, signal, subprocess, sys, time
die_with_parent(int(os.environ["SWITCHYARD_TEST_FIXTURE_PARENT"]))
open('/proc/self/comm', 'w').write('tmux: server')
panes = [subprocess.Popen(argv, start_new_session=True, preexec_fn=child_dies_with_me()) for argv in json.loads(sys.argv[1])]
open(sys.argv[2], 'w').write(json.dumps([p.pid for p in panes]))
def stop(*_):
    for p in panes:
        try: p.terminate()
        except OSError: pass
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
while True:
    try:
        while os.waitpid(-1, os.WNOHANG)[0]: pass
    except ChildProcessError: pass
    time.sleep(0.1)
"""

#: SYRD-616's provider: it runs each `spawn-*.json` request's command in a session of its own, as a CLI's tool does,
#: and with a second argument starts a daemon of its own in a session of its own, as Codex starts its app-server
#: (SYRD-589). Each dies with the provider, which dies with its pane.
PROVIDER = DIE_WITH_PARENT + """
import json, os, subprocess, sys, time
from pathlib import Path
die_with_parent(os.getppid())
ctl = Path(sys.argv[1])
if len(sys.argv) > 2:
    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(86400)', sys.argv[2]], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     preexec_fn=child_dies_with_me())
while True:
    for request in sorted(ctl.glob('spawn-*.json')):
        job = json.loads(request.read_text())
        child = subprocess.Popen(['bash', '-c', job['command']], cwd=job['cwd'], start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 preexec_fn=child_dies_with_me())
        request.with_suffix('.pid').write_text(str(child.pid))
        request.unlink()
    try:
        while os.waitpid(-1, os.WNOHANG)[0]: pass
    except ChildProcessError: pass
    time.sleep(0.05)
"""

#: The guardian: waits for the test process (argv: pid, start time, run id, ledger) to end, then stops the run's
#: marked processes and exits. Its own lifetime is the test's, plus one bounded stop.
GUARDIAN = """
import os, select, sys, time
sys.path.insert(0, os.environ["SWITCHYARD_TEST_FIXTURE_MODULE_DIR"])
import fixture_processes as fp
pid, start, run, ledger = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4]
try:
    fd = os.pidfd_open(pid)
except OSError:
    fd = None
if fd is not None and fp.start_time(pid) == start:
    select.select([fd], [], [])
fp.stop_marked(run, ledger, spare={os.getpid()})
"""


#: SYRD-1270: set by a stop signal to an owned run. A pool's threads are waited for on the way out and take no
#: signal, so a wait in one that nothing else would end looks here.
stopping = threading.Event()
#: Held by a thread while it starts a process, and taken by the stop handler before it reads what there is to end.
_starting = threading.RLock()


def _hold_thread_starts() -> None:
    """After a stop signal no thread but the main one starts a process. A pool's threads go on while the handler
    reads /proc: a case they started then was in nothing it read, and the pool was waited for until that case ended
    by itself. The main thread's starts are its cleanup's, and are left alone."""
    made = subprocess.Popen.__init__
    if getattr(made, "holds_thread_starts", False):
        return

    @functools.wraps(made)
    def start(self: subprocess.Popen, *args: Any, **kwargs: Any) -> None:
        if threading.current_thread() is threading.main_thread():
            made(self, *args, **kwargs)
            return
        with _starting:
            if stopping.is_set():
                raise SystemExit("stopped by a signal: a thread starts no further process")
            made(self, *args, **kwargs)

    start.holds_thread_starts = True
    subprocess.Popen.__init__ = start


def _proc(pid: int | str, name: str) -> bytes:
    """`/proc/<pid>/<name>`, by a call no guard or mock replaces (SYRD-1270). `host_state_guard` refuses the entry of
    anything not under the reader and python children inherit it, so the guardian took its test for ended and left, and
    no sweep saw a daemon. A run reads these only to tell its own: what it signals carries its mark, is under it or is
    in its ledger."""
    with _io.open(f"/proc/{pid}/{name}", "rb") as handle:
        return handle.read()


def _pids() -> list[int]:
    return [int(name) for name in posix.listdir("/proc") if name.isdigit()]


def _guards(pid: int) -> bool:
    try:
        return GUARDIAN_NAME.encode() in _proc(pid, "cmdline").split(b"\0")
    except OSError:
        return False


def start_time(pid: int) -> int | None:
    """The process's start time in clock ticks since boot, or None when it is gone (or a zombie)."""
    try:
        stat = _proc(pid, "stat").decode(errors="replace")
    except OSError:
        return None
    fields = stat[stat.rfind(")") + 2:].split()
    return None if fields[0] in ("Z", "X") else int(fields[19])


def marked(run: str) -> dict[int, int]:
    """Every live process carrying this run's mark: {pid: start time}. Another account's are not readable, and skipped."""
    needle = f"{RUN_ENV}={run}".encode()
    found: dict[int, int] = {}
    for pid in _pids():
        try:
            environ = _proc(pid, "environ")
        except OSError:
            continue
        if needle in environ.split(b"\0"):
            start = start_time(pid)
            if start is not None:
                found[pid] = start
    return found


def below(spare: int | None = None, also: Iterable[int] = ()) -> dict[int, int]:
    """Every process under this one or under one of `also`, {pid: start time}, less `spare` and what is under it."""
    return under([os.getpid(), *also], spare)


def under(roots: Iterable[int], spare: int | None = None) -> dict[int, int]:
    """Every process under one of `roots`, {pid: start time}, less `spare` and this process, and what is under them.

    A guardian of a run inside this one is left out too: it ends itself once its test has, and stopping or killing it
    with its test would leave that run's daemons to nobody (SYRD-1270)."""
    children: dict[int, list[int]] = {}
    for pid in _pids():
        try:
            stat = _proc(pid, "stat").decode(errors="replace")
        except OSError:
            continue
        children.setdefault(int(stat[stat.rfind(")") + 2:].split()[1]), []).append(pid)
    found: dict[int, int] = {}
    todo = list(roots)
    while todo:
        for pid in children.get(todo.pop(), []):
            start = start_time(pid)
            if pid not in (spare, os.getpid()) and start is not None and not _guards(pid):
                found[pid] = start
                todo.append(pid)
    return found


def end_below(spare: int | None = None, run: str | None = None) -> None:
    """SIGTERM what runs under this process now, and what carries `run`'s mark with what runs under that (a daemon --
    a tmux server, PostgreSQL -- is under no one here), and SIGKILL what of it is still there after the grace: `unshare
    --fork`, and the init of a pid namespace, take no notice of a SIGTERM. Returns at once, for a signal handler whose
    caller has a pool to cancel -- while this waited, its threads would start the next cases."""
    daemons = {pid: start for pid, start in (marked(run) if run else {}).items() if pid not in (os.getpid(), spare)}
    running = {**daemons, **below(spare, daemons)}

    def kill(*_: object) -> None:  # what was running at the signal, never what the cleanup starts after it
        for pid, start in running.items():
            signal_identity(pid, start, signal.SIGKILL)

    for pid, start in running.items():
        signal_identity(pid, start, signal.SIGTERM)
    signal.signal(signal.SIGALRM, kill)
    signal.setitimer(signal.ITIMER_REAL, STOP_GRACE_SECONDS)


def record(ledger: str | os.PathLike, identities: dict[int, int]) -> None:
    """Add identities to the ledger. A ledger that cannot be written -- its directory removed with a test that ended --
    never stops a cleanup: the mark still finds what carries it."""
    try:
        with open(ledger, "a", encoding="utf-8") as handle:
            for pid, start in identities.items():
                handle.write(f"{pid} {start}\n")
    except OSError:
        pass


def recorded(ledger: str | os.PathLike) -> dict[int, int]:
    try:
        lines = Path(ledger).read_text(encoding="utf-8").split()
    except OSError:
        return {}
    return {int(pid): int(start) for pid, start in zip(lines[::2], lines[1::2])}


def signal_identity(pid: int, start: int, sig: int) -> bool:
    """Send `sig` to exactly that process: through a pidfd, opened and then checked against the start time, so a pid
    reused since cannot be hit. False when it is already gone."""
    try:
        fd = os.pidfd_open(pid)
    except OSError:
        return False
    try:
        if start_time(pid) != start:
            return False
        signal.pidfd_send_signal(fd, sig)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def stop_marked(run: str, ledger: str | os.PathLike, *, spare: set[int] = frozenset(),
                grace: float = STOP_GRACE_SECONDS) -> dict[int, int]:
    """TERM, then KILL after `grace`, every process carrying the mark or in the ledger; returns what is still alive.

    Each signal goes to processes held still (SYRD-1310): whatever was found is SIGSTOPped, and looked past again until
    nothing new appears, before any of it is ended. Signalling after one look left a child started in between, with an
    environment of its own, to nobody once its parent was gone."""
    def living() -> dict[int, int]:
        ours = {pid: start for pid, start in {**recorded(ledger), **marked(run)}.items()
                if pid not in spare and start_time(pid) == start}
        # and what is under them: a daemon's child that dropped the mark is found while the daemon still lives
        found = {pid: start for pid, start in {**under(ours), **ours}.items() if pid not in spare}
        record(ledger, {pid: start for pid, start in found.items() if recorded(ledger).get(pid) != start})
        return found

    def none_left() -> bool:
        """Two looks: a process in the middle of its `execve` shows no environment, so no mark, for a moment."""
        if living():
            return False
        time.sleep(0.05)
        return not living()

    for sig in (signal.SIGTERM, signal.SIGKILL):
        targets: dict[int, int] = {}
        held_by = time.monotonic() + grace  # a bound on the holding, for a forker this account cannot stop
        while True:
            new = {pid: start for pid, start in living().items() if targets.get(pid) != start}
            if not new or time.monotonic() >= held_by:
                break
            for pid, start in new.items():
                signal_identity(pid, start, signal.SIGSTOP)
            targets.update(new)
        for pid, start in {**new, **targets}.items():
            signal_identity(pid, start, sig)
            signal_identity(pid, start, signal.SIGCONT)
        deadline = time.monotonic() + grace
        while not none_left() and time.monotonic() < deadline:
            time.sleep(0.05)
    return living()


def child_dies_with_this_process(sig: int = signal.SIGKILL) -> Callable[[], None]:
    """For a Popen call of the test's own: the child is sent `sig` (SIGKILL by default) when this process ends.

    SIGKILL is the default because it cannot be caught: a child that would keep running on SIGTERM, a handler that
    writes and goes on, would outlive the test. Pass SIGTERM only for a child that exits on it and runs its own cleanup
    then (its `finally`, its handler): a SIGKILL there would skip that cleanup.

    The kernel's parent-death signal is sent when the *thread* that started the child exits, so start a child from the
    thread that must keep it, which is the test's main thread for every stand-in in the suites.
    """
    parent = os.getpid()

    def die_with_test() -> None:
        import ctypes
        ctypes.CDLL(None, use_errno=True).prctl(1, int(sig), 0, 0, 0)
        if os.getppid() != parent:
            os._exit(1)
    return die_with_test


def mark() -> dict[str, str]:
    """SYRD-1270: the owned run's mark, for an environment a test builds from nothing. Without it what that
    environment starts -- a tmux server, a daemon -- is not found when the run ends, and stays."""
    return {RUN_ENV: os.environ[RUN_ENV]} if RUN_ENV in os.environ else {}


def standin(argv: list[str], **kwargs: Any) -> subprocess.Popen:
    """SYRD-1252: a stand-in process a test keeps alive as a pane's live process, for as long as the test runs.

    It is a direct child of the test, as a plain Popen would make it, so a suite that needs it as one still has it. Its
    streams are /dev/null unless the caller names them, so it never holds the test's output open: a pipe that reads the
    test's output (`timeout 100 python3 tests/x_test.py | tail`) ends with the test, not an hour after it. It is
    SIGKILLed when the test process ends, however that happens, a kill included. Inside `owned()` it is also recorded
    in the run's ledger, as `Run.popen` does. Other Popen arguments (cwd, env, start_new_session, preexec_fn: run before
    the one that ends it with the test) pass through.
    """
    for stream in ("stdin", "stdout", "stderr"):
        kwargs.setdefault(stream, subprocess.DEVNULL)
    dies_with_test = child_dies_with_this_process()
    before = kwargs.pop("preexec_fn", None)  # a caller's own preexec runs first, in the child, then this one

    def preexec() -> None:
        if before is not None:
            before()
        dies_with_test()
    process = subprocess.Popen(argv, preexec_fn=preexec, **kwargs)
    if current is not None:
        current.track(process.pid)
    return process


OLD_PANE_SLEEPER = 'subprocess.Popen(["sleep", "3600"])'


def keep_historical_panes_with_their_child(tree: Path) -> Path:
    """SYRD-1252: a historical tree's pane sleepers die with the child that starts them, as this module's stand-ins do.

    A tree that is main as it stood before a ticket carries the router helper as it was then, which starts its pane
    stand-ins with a plain Popen: no parent-death signal, so they outlive a scenario child killed by a time limit or
    by a kill of the test. This gives that one copy of the helper the stand-in, and this module beside it. Any other
    text is left as it was; a helper that carries the old call more than once is refused, not guessed at.
    """
    helper = tree / "tests" / "router_role_board_test.py"
    if not helper.exists():
        return tree
    text = helper.read_text()
    count = text.count(OLD_PANE_SLEEPER)
    assert count in (0, 1), f"{helper}: {count} old pane sleepers, expected at most one"
    if count == 1:
        text = text.replace(OLD_PANE_SLEEPER, 'fixture_processes.standin(["sleep", "3600"])', 1)
        text = text.replace("import subprocess\n", "import subprocess\nimport fixture_processes  # SYRD-1252\n", 1)
        assert "import fixture_processes  # SYRD-1252" in text, f"{helper}: no subprocess import to follow"
        helper.write_text(text)
    shutil.copy2(Path(__file__).resolve(), tree / "tests" / "fixture_processes.py")
    return tree


class Run:
    """One owned run: its mark, its ledger, its guardian."""

    def __init__(self, directory: Path) -> None:
        self.id = uuid.uuid4().hex
        self.ledger = directory / "fixture-processes.ledger"
        self.guardian: subprocess.Popen | None = None
        self.before: dict[int, int] = {}  # what was under this process already: not this run's

    def preexec(self):
        """For the test's own Popen calls: the child dies with this process."""
        return child_dies_with_this_process()

    def popen(self, argv: list[str], **kwargs: Any) -> subprocess.Popen:
        """A fixture process of the test's own, recorded by identity the moment it exists."""
        process = subprocess.Popen(argv, preexec_fn=self.preexec(), **kwargs)
        self.track(process.pid)
        return process

    def track(self, *pids: int) -> None:
        record(self.ledger, {pid: start for pid in pids if (start := start_time(pid)) is not None})

    def tracked_from_birth(self) -> Callable[[], None]:
        """For `preexec_fn`: the child records itself before it execs (SYRD-1310). `track()` after `Popen` returns is
        too late when this process is killed in between and the child execs into something without the mark."""
        return lambda: self.track(os.getpid())

    def sweep(self) -> None:
        """Record every process of the run alive now, so the sentinel knows each one by identity: what carries its
        mark, and what has come under this process since it began. The mark alone misses a child that was just started
        -- its environment reads empty for a moment -- and one started with an environment of its own (SYRD-1270)."""
        spare = self.guardian.pid if self.guardian else None
        found = {**{pid: start for pid, start in below(spare).items() if self.before.get(pid) != start},
                 **marked(self.id)}
        found.pop(os.getpid(), None)
        if self.guardian is not None:
            found.pop(self.guardian.pid, None)
        record(self.ledger, {pid: start for pid, start in found.items() if recorded(self.ledger).get(pid) != start})

    def sentinel(self) -> list[str]:
        """Each recorded identity, or marked process, still alive: "pid start command". Empty when all are gone."""
        spare = {os.getpid()} | ({self.guardian.pid} if self.guardian else set())

        def living() -> dict[int, int]:
            return {pid: start for pid, start in {**recorded(self.ledger), **marked(self.id)}.items()
                    if pid not in spare and start_time(pid) == start}

        alive = living()
        # And again, twice over: a process just started shows no mark until its environment is in place, for longer on a
        # busy processor. stop_marked() has looked before the cleanup asks, so this look is for a gap longer than that
        # one's. Measured (SYRD-1302, Audit): a detached process whose mark stays unreadable past about 0.2 s was left
        # with the guardian retired; the third look moves that limit to about 0.25 s. It does not cover a longer gap.
        for _ in range(2):
            if alive:
                break
            time.sleep(0.05)
            alive = living()
        named = []
        for pid, start in sorted(alive.items()):
            try:
                command = _proc(pid, "cmdline").replace(b"\0", b" ").decode(errors="replace")[:120]
            except OSError:
                command = "?"
            named.append(f"{pid} {start} {command}")
        return named


@contextlib.contextmanager
def owned(directory: str | os.PathLike, *, keep_ignored: bool = False) -> Iterator[Run]:
    """Own every process this test starts from here on; stop them all, by identity, on every way out.

    Each run has its own mark: a run inside another's process (a suite's "before" child) owns its own descendants,
    and its cleanup never reaches its parent's. The child itself still carries the parent's mark, as it was started.
    With `keep_ignored`, a stop signal this process ignores (`nohup`) stays ignored (SYRD-1310).
    """
    global current
    run, outer = Run(Path(directory)), current
    run.before = below()
    current = run
    previous_env = {key: os.environ.get(key) for key in (RUN_ENV, LEDGER_ENV, "SWITCHYARD_TEST_FIXTURE_PARENT",
                                                         "SWITCHYARD_TEST_FIXTURE_MODULE_DIR")}
    os.environ.update({RUN_ENV: run.id, LEDGER_ENV: str(run.ledger), "SWITCHYARD_TEST_FIXTURE_PARENT": str(os.getpid()),
                       "SWITCHYARD_TEST_FIXTURE_MODULE_DIR": str(Path(__file__).resolve().parent)})
    handlers = {}
    _hold_thread_starts()

    def leave(signum, _frame):
        # SYRD-1270: a pool or a join on the way to the cleanup below waits for its running cases, so end what runs
        # under this process first; a signal to the test alone reaches none of them.
        stopping.set()
        if _starting.acquire(timeout=30):  # a start under way is finished, and no other begins: all of them are read
            _starting.release()
        end_below(run.guardian.pid if run.guardian else None, run.id)
        raise SystemExit(128 + signum)

    try:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            if not (keep_ignored and signal.getsignal(sig) is signal.SIG_IGN):
                handlers[sig] = signal.signal(sig, leave)
    except ValueError:  # not the main thread: the parent-death signal and the guardian still hold
        pass
    # The guardian takes no stop signal -- a closed session or a stopped scope sends one to everything in it, and it
    # has this run to finish. Blocked here, the signals are blocked in it from its first instruction (SYRD-1270).
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, (signal.SIGTERM, signal.SIGINT, signal.SIGHUP))
    try:
        run.guardian = subprocess.Popen([sys.executable, "-c", GUARDIAN, str(os.getpid()), str(start_time(os.getpid())),
                                         run.id, str(run.ledger), GUARDIAN_NAME], start_new_session=True,
                                        stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
    try:
        yield run
    finally:
        # Cleanup is not re-entrant (Audit on 4044ec42): a second TERM, INT or HUP while it waits out the TERM grace
        # is recorded, not raised, so it can never abort the sweep. First, before anything else here.
        deferred: list[int] = []
        for sig in handlers:
            signal.signal(sig, lambda signum, _frame: deferred.append(signum))
        leaving = sys.exc_info()[0] is not None
        try:
            run.sweep()
            stop_marked(run.id, run.ledger, spare={os.getpid(), run.guardian.pid})
            left = run.sentinel()
        except BaseException:
            left = ["the cleanup failed"]
            raise
        finally:
            current = outer
            for key, value in previous_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            # The guardian is retired only once nothing of the run is alive. Otherwise it stays, and finishes the
            # job when this process ends -- it is bounded by this process's life, and by one stop after it.
            if not left:
                signal_identity(run.guardian.pid, start_time(run.guardian.pid) or -1, signal.SIGKILL)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    run.guardian.wait(timeout=5)
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
        if deferred and not leaving:
            raise SystemExit(128 + deferred[0])  # a signal that came during cleanup, honoured once it is done


def owned_main(main: Callable[[], int]) -> int:
    """SYRD-1270: a suite's `main` as an owned run. A real tmux server is a daemon of its own: stopping the test, or
    its group, leaves it with its panes and clients. Here the run's mark reaches them however the suite ends."""
    with tempfile.TemporaryDirectory(prefix="syrd1270-own.") as own:
        with owned(own) as run:
            code = main()
        left = run.sentinel()
    assert not left, f"FAILED CHECK: every process this suite started is gone, by pid and start time: {left}"
    return code


if __name__ == "__main__":  # `fixture_processes.py CMD...`: CMD as an owned run, for a suite that is a shell script
    # Popen().wait(), not call(): that kills its child at once on a signal, before a script's own exit trap has run.
    raise SystemExit(owned_main(lambda: subprocess.Popen(sys.argv[1:]).wait()))
