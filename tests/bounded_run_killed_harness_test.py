#!/usr/bin/env python3
"""SYRD-1310: a harness that is stopped or killed leaves nothing it started behind.

Each case runs a real `bounded_run` harness on a command that loops without end,
stops the harness, and counts what is left. This process is a child subreaper, so
whatever the harness orphans comes under it, whatever it did to its session or
environment. The whole suite is an owned run, so a red case leaves no loop.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

import bounded_run as br  # noqa: E402
import fixture_processes  # noqa: E402

#: A hang guard only: a stop takes the grace of `fixture_processes`, a few seconds at most.
HANG_GUARD_SECONDS = 30.0

#: The endless command. It has a helper in a session of its own with an environment built from nothing, and with a
#: third argument "daemon" one whose parent has already exited. It writes its ready file once all of them run.
LOOP = '''
import os, subprocess, sys, time
ready, token = sys.argv[1], sys.argv[2]
FOR_EVER = "import time\\nwhile True: time.sleep(0.05)"
quiet = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
subprocess.Popen([sys.executable, "-c", FOR_EVER, token], env={}, **quiet)
if "daemon" in sys.argv[3:]:
    subprocess.run([sys.executable, "-c",
                    "import subprocess, sys; subprocess.Popen([sys.executable, '-c', %r, %r], start_new_session=True)"
                    % (FOR_EVER, token)], stdin=subprocess.DEVNULL, check=True)
open(ready, "w").write("ready")
while True:
    time.sleep(0.05)
'''

#: A suite that passes on the clean tree and loops without end on the mutant.
SUITE = '''
import os, sys
import value
if value.LOOP:
    os.execv(sys.executable, [sys.executable, "loop.py", *sys.argv[1:]])
'''


def descendants(spare: set[int]) -> dict[int, str]:
    """Every live process under this one, {pid: command line}; zombies of our own are reaped on the way."""
    found: dict[int, str] = {}
    todo = [os.getpid()]
    while todo:
        parent = todo.pop()
        for entry in Path(f"/proc/{parent}/task").glob("*/children"):
            try:
                children = [int(pid) for pid in entry.read_text().split()]
            except OSError:
                continue
            for pid in children:
                if pid in spare:
                    continue
                if fixture_processes.start_time(pid) is None:
                    if parent == os.getpid():
                        try:
                            os.waitpid(pid, os.WNOHANG)
                        except ChildProcessError:
                            pass
                    continue
                try:
                    found[pid] = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
                except OSError:
                    continue
                todo.append(pid)
    return found


def wait_until(what: str, ready) -> None:
    deadline = time.monotonic() + HANG_GUARD_SECONDS
    while not ready():
        assert time.monotonic() < deadline, f"FAILED CHECK: {what}"
        time.sleep(0.005)


def harness_argv(shape: str, tmp: Path, token: str) -> list[str]:
    tool = str(ROOT / "tests" / "bounded_run.py")
    loop = [sys.executable, "loop.py", str(tmp / "ready"), token]
    if shape == "run":
        return [sys.executable, tool, "run", "--", *loop, "daemon"]
    if shape == "run-env-i":  # the command itself drops the run's mark
        return [sys.executable, tool, "run", "--", "env", "-i", *loop]
    if shape == "library-env":  # a caller that gives an environment of its own
        probe = (f"import sys; sys.path.insert(0, {str(ROOT / 'tests')!r}); import bounded_run\n"
                 f"bounded_run.run_bounded({[*loop, 'daemon']!r}, timeout=None, env={{'PATH': '/usr/bin:/bin'}})")
        return [sys.executable, "-c", probe]
    if shape == "start-unfinished":  # the harness is held between starting the command and anything it does next
        probe = (f"import subprocess, sys, time; sys.path.insert(0, {str(ROOT / 'tests')!r}); import bounded_run\n"
                 "class Held(subprocess.Popen):\n"
                 "    def __init__(self, argv, **kwargs):\n"
                 "        super().__init__(argv, **kwargs)\n"
                 "        if argv[0] == 'env':\n"
                 "            time.sleep(600)\n"
                 "subprocess.Popen = Held\n"
                 f"bounded_run.run_bounded({['env', '-i', *loop]!r}, timeout=None)")
        return [sys.executable, "-c", probe]
    assert shape == "mutate", shape
    (tmp / "plan.json").write_text(json.dumps({
        "root": str(tmp), "clean_seconds": [1], "suites": [[sys.executable, "suite.py", *loop[2:], "daemon"]],
        "mutants": [{"name": "never ends", "path": "value.py", "edits": [["LOOP = False", "LOOP = True"]]}]}))
    return [sys.executable, tool, "mutate", str(tmp / "plan.json")]


#: how the harness is stopped: the signal, whether its whole group gets it, and the exit codes it may end with
STOPS = {
    "SIGTERM": (signal.SIGTERM, False, 128 + signal.SIGTERM),
    "Ctrl-C": (signal.SIGINT, True, 128 + signal.SIGINT),
    "SIGKILL": (signal.SIGKILL, False, -signal.SIGKILL),
    "SIGKILL to the group": (signal.SIGKILL, True, -signal.SIGKILL),  # as `timeout -s KILL` does
}


def stopped_harness(shape: str, stop: str, moment: str, spare: set[int]) -> None:
    case = f"{shape}, {stop}, {moment}"
    with tempfile.TemporaryDirectory(prefix="s1310.") as d:
        tmp = Path(d)
        token = f"syrd1310-{os.getpid()}-{tmp.name}"
        (tmp / "loop.py").write_text(LOOP)
        (tmp / "suite.py").write_text(SUITE)
        (tmp / "value.py").write_text("LOOP = False\n")
        harness = subprocess.Popen(harness_argv(shape, tmp, token), cwd=tmp, start_new_session=True,
                                   env={**os.environ, "TMPDIR": d}, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if moment == "right after the start":
            wait_until(f"{case}: the command never started", lambda: any(
                token in command and pid != harness.pid for pid, command in descendants(spare).items()))
        else:
            wait_until(f"{case}: the command never reached its loop", (tmp / "ready").exists)
        signum, group, expected = STOPS[stop]
        (os.killpg if group else os.kill)(harness.pid, signum)
        wait_until(f"{case}: the harness did not end", lambda: harness.poll() is not None)

        def nothing_left() -> bool:
            if descendants(spare):
                return False
            time.sleep(0.1)  # a second look: a process being reparented is in neither list for a moment
            return not descendants(spare)

        deadline = time.monotonic() + HANG_GUARD_SECONDS
        while not nothing_left():
            assert time.monotonic() < deadline, f"FAILED CHECK: {case}: left running: {descendants(spare)}"
            time.sleep(0.05)
        assert harness.returncode == expected, f"FAILED CHECK: {case}: exit {harness.returncode}, not {expected}"
        if signum != signal.SIGKILL:
            assert (tmp / "value.py").read_text() == "LOOP = False\n", f"FAILED CHECK: {case}: the file stayed mutated"


def an_ignored_signal_stays_ignored(spare: set[int]) -> None:
    """`nohup`: the harness was started with SIGHUP ignored, and a hangup does not end its run."""
    with tempfile.TemporaryDirectory(prefix="s1310.") as d:
        tmp = Path(d)
        command = ("import os, time; open('started', 'w').close()\n"
                   "while not os.path.exists('go'): time.sleep(0.02)\n"
                   "print('done')")
        harness = subprocess.Popen([sys.executable, str(ROOT / "tests" / "bounded_run.py"), "run", "--",
                                    sys.executable, "-c", command], cwd=tmp, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))
        wait_until("nohup: the command never started", (tmp / "started").exists)
        harness.send_signal(signal.SIGHUP)
        time.sleep(0.5)
        (tmp / "go").touch()
        out, err = harness.communicate(timeout=HANG_GUARD_SECONDS)
        assert (harness.returncode, out) == (0, "done\n"), \
            f"FAILED CHECK: an ignored SIGHUP ended the run: exit {harness.returncode}, {out!r}, {err!r}"


#: A plan that sends itself a stop signal at one exact point between two commands, or in a write of the mutated file.
PLAN = '''
import os, signal, sys
from pathlib import Path
sys.path.insert(0, %(tests)r)
import bounded_run as br
at, signum = sys.argv[1], int(sys.argv[2])
ran, sent = [], []
def stop():
    if not sent:
        sent.append(1)
        os.kill(os.getpid(), signum)
real_run, write_text, write_bytes = br.run_bounded, Path.write_text, Path.write_bytes
def run_bounded(argv, **kwargs):
    ran.append(1)
    if (at, len(ran)) in (("before the first command", 1), ("between two commands", 2)):
        stop()
    return real_run(argv, **kwargs)
def mutated(self, *args, **kwargs):
    write_text(self, *args, **kwargs)
    if at == "as the file is mutated" and self.name == "value.py":
        stop()
def restored(self, *args, **kwargs):
    if at == "as the file is restored" and self.name == "value.py":
        stop()
    return write_bytes(self, *args, **kwargs)
br.run_bounded, Path.write_text, Path.write_bytes = run_bounded, mutated, restored
br.run_mutation_plan([br.Mutant("m", "value.py", (("LOOP = False", "LOOP = True"),))], [["true"], ["true"]],
                     root=".", clean_seconds=[1, 1])
'''


def a_stop_anywhere_in_a_plan_restores_the_file() -> int:
    cases = 0
    for at in ("before the first command", "between two commands", "as the file is mutated", "as the file is restored"):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with tempfile.TemporaryDirectory(prefix="s1310.") as d:
                tmp = Path(d)
                (tmp / "value.py").write_bytes(b"LOOP = False\n")
                ran = subprocess.run([sys.executable, "-c", PLAN % {"tests": str(ROOT / "tests")}, at, str(int(signum))],
                                     cwd=tmp, env={**os.environ, "TMPDIR": d}, stdin=subprocess.DEVNULL,
                                     capture_output=True, text=True, timeout=HANG_GUARD_SECONDS)
                got = (ran.returncode, (tmp / "value.py").read_text())
                assert got == (128 + signum, "LOOP = False\n"), \
                    f"FAILED CHECK: {signal.Signals(signum).name} {at}: {got}, {ran.stderr[-300:]!r}"
                cases += 1
    return cases


def a_child_started_while_being_stopped_is_stopped_too(spare: set[int]) -> None:
    """The guardian's order, forced: it has looked, then the command starts a child with an environment of its own,
    then the signals go. Signalling only what the one look saw ended the parent and lost the child."""
    with tempfile.TemporaryDirectory(prefix="s1310.") as d:
        tmp = Path(d)
        command = ("import os, subprocess, sys, time\n"
                   "while not os.path.exists('go'): time.sleep(0.005)\n"
                   "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3600)'], env={}, "
                   "start_new_session=True)\n"
                   "open('spawned', 'w').close()\n"
                   "while True: time.sleep(0.05)\n")
        run = f"syrd1310-order-{os.getpid()}"
        process = subprocess.Popen([sys.executable, "-c", command], cwd=tmp, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,  # SYRD-1323: the R2 guard
                                   env={**os.environ, fixture_processes.RUN_ENV: run})
        wait_until("forced order: the command never showed its mark",
                   lambda: process.pid in fixture_processes.marked(run))
        real = fixture_processes.signal_identity
        held: list[int] = []  # the command was SIGSTOPped: a SIGTERM then waits for the SIGCONT

        def late(pid: int, start: int, sig: int) -> bool:
            if not (tmp / "go").exists():  # the first signal, of any kind: the look before it is done
                (tmp / "go").touch()
                wait_until("forced order: the child never started", (tmp / "spawned").exists)
            sent = real(pid, start, sig)
            if pid == process.pid:
                if sig == signal.SIGSTOP:
                    held.append(pid)
                elif sig == (signal.SIGCONT if held else signal.SIGTERM):  # that ends it: gone before the next look
                    wait_until("forced order: the command did not end",
                               lambda: fixture_processes.start_time(pid) is None)
            return sent

        fixture_processes.signal_identity = late
        try:
            left = fixture_processes.stop_marked(run, tmp / "ledger", spare={os.getpid(), *spare})
        finally:
            fixture_processes.signal_identity = real
        process.wait(timeout=HANG_GUARD_SECONDS)
        assert (tmp / "spawned").exists(), "the order was not forced; the case proves nothing"
        deadline = time.monotonic() + HANG_GUARD_SECONDS
        while descendants(spare):
            assert time.monotonic() < deadline, f"FAILED CHECK: forced order: left running: {descendants(spare)}"
            time.sleep(0.05)
        assert not left, left


def main() -> int:
    assert br._become_subreaper(), "this host cannot make a subreaper; the suite would prove nothing"
    owner = fixture_processes.current
    spare = {owner.guardian.pid}  # this suite's own guardian, the one process that is meant to stay
    cases = 0
    for shape in ("run", "run-env-i", "library-env", "mutate", "start-unfinished"):
        for stop in STOPS:
            for moment in ("right after the start", "in the loop"):
                if shape == "start-unfinished" and moment != "in the loop":
                    continue  # the harness never gets past the start: the loop is reached while it is still in it
                stopped_harness(shape, stop, moment, spare)
                cases += 1
    an_ignored_signal_stays_ignored(spare)
    a_child_started_while_being_stopped_is_stopped_too(spare)
    cases += 2 + a_stop_anywhere_in_a_plan_restores_the_file()
    print(f"bounded_run_killed_harness_test: {cases} cases ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))
