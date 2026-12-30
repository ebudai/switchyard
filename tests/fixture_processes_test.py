#!/usr/bin/env python3
"""SYRD-681: no fixture process outlives its test, however the test ends.

A harness owns a run (`fixture_processes.owned`) and starts what SYRD-616's suites start, with their own fixture code:
the fake tmux server, a provider in its pane, the provider's app-server daemon in a session of its own, a tool command
spinning `while :; do :; done # stale-681` in a session of its own, and a tool command whose own child (`sleep`) no
parent-death signal reaches. It records each one's pid and start time, then ends:

* normally; with a failed assertion;
* by SIGTERM, as a timeout ends it; by SIGINT; by SIGHUP, as a closed session does;
* by SIGKILL, which runs nothing at all, as a killed parent or an exhausted budget does.

After each, every one of those identities is gone within a bound -- checked by pid AND start time -- and so is the
run's guardian. A decoy outside the run, with exactly the busy loop's command line, is still running: nothing is
stopped by its name.

The suite owns what it starts itself -- the decoy, each harness, the identity test's sleeper -- in a run of its own,
so a SIGKILLed suite leaves none of them either: `--suite-probe` is the suite as an external timeout finds it, and
`test_a_killed_suite_leaves_nothing` kills it and checks every outer and inner identity (Audit on 8f59b613).

A stop signal also ends what runs under a test before the pools it is waiting for are done, and no case still queued
in them starts anything (SYRD-1270).

All of it holds in a suite behind `host_state_guard`, which refuses its children the `/proc` of anyone else.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import fixture_processes as fp  # noqa: E402

CHECKS = 0
BUSY = "while :; do :; done # stale-681"
GONE_WITHIN = 15.0

HARNESS = """
import json, os, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import fixture_processes as fp
work, mode = Path(sys.argv[2]), sys.argv[3]
try:
  with fp.owned(work) as run:
      ctl = work / "ctl"
      ctl.mkdir()
      tmux = run.popen([sys.executable, "-c", fp.TMUX_SERVER,
                        json.dumps([[sys.executable, "-c", fp.PROVIDER, str(ctl), "app-server-daemon-681"],
                                    ["sleep", "600"]]),  # a pane that sets nothing itself: only its start reaches it
                        str(work / "panes.json")], stdin=subprocess.DEVNULL)
      # One of the test's own, as SYRD-616's suite starts a service: only the run's own start reaches it.
      service = run.popen(["sleep", "601"], start_new_session=True, stdin=subprocess.DEVNULL)
      def wait_for(path):
          for _ in range(400):
              if path.exists() and path.read_text().strip():
                  return path.read_text()
              time.sleep(0.025)
          raise AssertionError(f"never written: {path}")
      provider, bare_pane = json.loads(wait_for(work / "panes.json"))
      def spawn(n, command):
          (ctl / f"spawn-{n:03d}.json").write_text(json.dumps({"cwd": str(work), "command": command}))
          return int(wait_for(ctl / f"spawn-{n:03d}.pid"))
      busy = spawn(0, sys.argv[4])
      # Its own child ignores TERM, as a stubborn tool's child may: only the KILL that follows stops it.
      nested = spawn(1, "(trap '' TERM; exec sleep 600) & wait")
      # A command that drops its environment, and with it the run's mark: only the parent-death signal reaches it.
      unmarked = spawn(2, "exec env -i bash -c 'while :; do sleep 0.2; done # unmarked-681'")
      def children(parent, needle):
          for _ in range(400):
              for entry in Path("/proc").iterdir():
                  try:
                      stat = (entry / "stat").read_text()
                      cmd = (entry / "cmdline").read_bytes()
                  except OSError:
                      continue
                  if entry.name.isdigit() and int(stat.rsplit(")", 1)[1].split()[1]) == parent and needle in cmd:
                      return int(entry.name)
              time.sleep(0.025)
          raise AssertionError(f"no child of {parent} with {needle}")
      daemon = children(provider, b"app-server-daemon-681")
      grandchild = children(nested, b"sleep")
      ids = {name: [pid, fp.start_time(pid)] for name, pid in
             {"tmux": tmux.pid, "provider": provider, "daemon": daemon, "busy": busy, "nested": nested,
              "grandchild": grandchild, "unmarked": unmarked, "bare_pane": bare_pane, "service": service.pid,
              "guardian": run.guardian.pid}.items()}
      (work / "ids.json").write_text(json.dumps(ids))
      if mode == "ok":
          pass
      elif mode == "fail":
          raise AssertionError("FAILED CHECK: a test that fails")
      else:
          time.sleep(600)
finally:
    # What is still alive the moment the run's own cleanup has finished, before this process exits and the
    # parent-death signal or the guardian could do it instead.
    left = run.sentinel() if "run" in dir() else ["no run"]
    (work / "finally").write_text(json.dumps(left))
"""


#: An owned run stopped while its main thread waits for a pool, as `claude_sdk_real_stop_test`'s does. Each thread
#: waits for one thing that nothing but the signal ends, and says whether it did; the 30 s are a hang guard. One
#: start is still under way when the signal comes, and one case is still queued behind the five threads.
POOLED = """
import os, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import fixture_processes as fp
work = Path(sys.argv[2])
QUIET = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

def sleeper_under(parent):
    for _ in range(400):
        for entry in Path("/proc").iterdir():
            try:
                stat, cmd = (entry / "stat").read_text(), (entry / "cmdline").read_bytes()
            except OSError:
                continue
            if int(stat.rsplit(")", 1)[1].split()[1]) == parent and cmd.startswith(b"sleep"):
                return int(entry.name)
        time.sleep(0.025)
    raise AssertionError(f"no sleeper under {parent}")

class SlowToStart(dict):  # read by Popen before it forks: the start is under way for as long as this takes
    def items(self):
        (work / "starting").write_text("now")
        time.sleep(5)
        return super().items()

def under_way():
    waited_for("under_way", subprocess.Popen(["sleep", "600"], env=SlowToStart(os.environ), **QUIET).pid)

def queued():
    try:
        child = subprocess.Popen(["sleep", "600"], **QUIET)
    except SystemExit:
        (work / "queued").write_text("refused")
        return
    waited_for("queued", child.pid)

def waited_for(name, pid):
    start, deadline = fp.start_time(pid), time.monotonic() + 30
    if start is not None:  # one whose start was under way at the signal may be ended before this line is reached
        (work / f"{name}.id").write_text(f"{pid} {start}")
        while fp.start_time(pid) == start and time.monotonic() < deadline:
            time.sleep(0.05)
    (work / name).write_text("ended" if start is None or fp.start_time(pid) != start else "outlived the wait")

def main():
    # A daemon as tmux is one: what started it has exited, so it is under no one here. Its child drops the mark.
    start = ("import subprocess as s; print(s.Popen(['bash', '-c', 'env -i sleep 600 & wait'], stdin=s.DEVNULL,"
             " stdout=s.DEVNULL, stderr=s.DEVNULL, start_new_session=True).pid)")
    daemon = int(subprocess.run([sys.executable, "-c", start], capture_output=True, text=True, check=True,
                                env={"PATH": os.environ["PATH"], **fp.mark()}).stdout)  # built from nothing
    pane = sleeper_under(daemon)
    stubborn = subprocess.Popen(["bash", "-c", "trap '' TERM; sleep 600; :"], **QUIET)
    sleeper_under(stubborn.pid)  # the trap is set
    with ThreadPoolExecutor(5) as pool:
        done = [pool.submit(waited_for, name, pid)
                for name, pid in (("daemon", daemon), ("pane", pane), ("stubborn", stubborn.pid))]
        done.append(pool.submit(lambda: (work / "told").write_text(str(fp.stopping.wait(30)))))
        done.append(pool.submit(under_way))
        done.append(pool.submit(queued))
        while not all((work / name).exists() for name in ("daemon.id", "pane.id", "stubborn.id", "starting")):
            time.sleep(0.02)
        (work / "ready").write_text("ready")
        for one in done:  # where the signal arrives; leaving the block then waits for the pool
            one.result()
    return 0

raise SystemExit(fp.owned_main(main))
"""


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def gone(ids: dict, within: float = GONE_WITHIN) -> list[str]:
    """Which identities are still alive after `within` seconds."""
    deadline = time.monotonic() + within
    while True:
        alive = [name for name, (pid, start) in ids.items() if fp.start_time(pid) == start]
        if not alive or time.monotonic() >= deadline:
            return alive
        time.sleep(0.1)


def start_harness(work: Path, mode: str, log) -> subprocess.Popen:
    """A harness, owned by this suite's own run (Audit on 8f59b613): it dies with the suite, and the suite's guardian
    stops it after a SIGKILLed suite. Its own run, inside, has its own mark."""
    return fp.current.popen([sys.executable, "-c", HARNESS, str(HERE), str(work), mode, BUSY],
                            start_new_session=True, stdin=subprocess.DEVNULL, stdout=log, stderr=log)


def start_decoy() -> subprocess.Popen:
    """The busy loop's exact command line (sleeping, not spinning), outside every harness's run -- but this suite's:
    a harness's cleanup must leave it alone, and the suite's own end must not."""
    return fp.standin(["bash", "-c", BUSY.replace(":; done", "sleep 0.2; done")], start_new_session=True)


def run_harness(mode: str, end: int | None, guardian_too: bool = False,
                then: int | None = None) -> tuple[dict, int | None, str, list | None]:
    # A harness's guardian may still be writing its ledger here after the harness exits: the directory outlives it
    # until its processes are gone, and a straggling write never fails the case -- the identity checks do that.
    with tempfile.TemporaryDirectory(prefix=f"syrd681-{mode}.", ignore_cleanup_errors=True) as raw:
        work = Path(raw)
        # Files, not pipes: a process that wrongly survives must not hold the harness's output open.
        log = open(work / "harness.log", "w+")
        harness = start_harness(work, mode, log)
        deadline = time.monotonic() + 30
        while not (work / "ids.json").exists() and harness.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        ids = json.loads((work / "ids.json").read_text()) if (work / "ids.json").exists() else {}
        if guardian_too and ids:
            fp.signal_identity(*ids["guardian"], signal.SIGKILL)
        if end is not None and harness.poll() is None:
            os.kill(harness.pid, end)
        if then is not None:
            time.sleep(0.4)  # inside the cleanup's TERM grace: the TERM-proof grandchild keeps it waiting
            if harness.poll() is None:
                os.kill(harness.pid, then)
        try:
            harness.wait(timeout=30)
        except subprocess.TimeoutExpired:
            harness.kill()
            harness.wait(timeout=10)
        log.seek(0)
        err = log.read()
        log.close()
        gone({name: ident for name, ident in ids.items() if not (guardian_too and name == "grandchild")})
        cleaned = json.loads((work / "finally").read_text()) if (work / "finally").exists() else None
        return ids, harness.returncode, err[-600:], cleaned


def test_every_way_out_leaves_nothing() -> None:
    # A decoy outside the run, with exactly the busy loop's command line (sleeping, not spinning): it must survive.
    decoy = start_decoy()
    try:
        decoy_start = fp.start_time(decoy.pid)
        for mode, end, label in (("ok", None, "a test that passes"), ("fail", None, "a test whose check fails"),
                                 ("hang", signal.SIGTERM, "a test its timeout TERMs"),
                                 ("hang", signal.SIGINT, "a test interrupted"),
                                 ("hang", signal.SIGHUP, "a test whose session closes"),
                                 ("hang", signal.SIGKILL, "a test SIGKILLed, which runs no cleanup of its own"),
                                 # Audit on 4044ec42: a second signal while the cleanup waits out its TERM grace.
                                 ("hang", (signal.SIGTERM, signal.SIGHUP), "a TERMed test HUPed during its cleanup"),
                                 ("hang", (signal.SIGTERM, signal.SIGINT), "a TERMed test interrupted during its cleanup"),
                                 ("hang", (signal.SIGTERM, signal.SIGTERM), "a TERMed test TERMed again during its cleanup"),
                                 # ... and one while a test that passed is cleaning up: honoured once it is done.
                                 ("ok", (None, signal.SIGTERM), "a passing test TERMed during its cleanup")):
            end, then = end if isinstance(end, tuple) else (end, None)
            ids, code, err, cleaned = run_harness(mode, end, then=then)
            check(set(ids) == {"tmux", "provider", "daemon", "busy", "nested", "grandchild", "unmarked", "bare_pane",
                               "service", "guardian"}
                  and all(start for _pid, start in ids.values()),
                  f"{label}: the harness started every fixture process, each known by pid and start time: {ids} {err}")
            left = gone(ids)
            check(left == [], f"{label} (exit {code}): every fixture process is gone, by identity: still alive {left}")
            check(mode != "fail" or "a test that fails" in err, f"{label}: the failure itself is reported: {err}")
            check((cleaned == []) if end != signal.SIGKILL else cleaned is None,
                  f"{label}: the test's own cleanup ran, and left nothing, unless it was SIGKILLed: {cleaned}")
            want = 128 + end if end not in (None, signal.SIGKILL) else (128 + then if then else None)
            check(want is None or code == want, f"{label}: it exits as the first signal says ({want}): {code}")
            check(fp.start_time(decoy.pid) == decoy_start,
                  f"{label}: the decoy with the same command line, outside the run, still runs")
        # The guardian killed too, then the test: only the parent-death chain is left, and it ends every fixture
        # process but a tool command's own child, which only the guardian reaches -- that one is stopped here.
        ids, code, err, cleaned = run_harness("hang", signal.SIGKILL, guardian_too=True)
        chain = {name: ident for name, ident in ids.items() if name not in ("grandchild", "guardian")}
        check(len(chain) == 8 and gone(chain) == [],
              f"with the guardian gone too, the parent-death signal alone ends the server, the provider, its daemon and "
              f"its commands: still alive {gone(chain, 0.0)}")
        if "grandchild" in ids:
            fp.signal_identity(*ids["grandchild"], signal.SIGKILL)
        check(fp.start_time(decoy.pid) == decoy_start, "and the decoy still runs")
    finally:
        fp.signal_identity(decoy.pid, fp.start_time(decoy.pid) or -1, signal.SIGKILL)
        decoy.wait(timeout=10)


def test_a_stop_ends_what_runs_before_a_pool_is_waited_for() -> None:
    """SYRD-1270: a pool is waited for on the way to the cleanup, so the signal itself ends what its threads wait on."""
    for label, send in (("to the test alone", os.kill), ("to its group", os.killpg)):
        stop_a_pooled_run(label, send)


def stop_a_pooled_run(label: str, send) -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1270-pool.", ignore_cleanup_errors=True) as raw:
        work = Path(raw)
        said = lambda name: (work / name).read_text() if (work / name).exists() else None
        with open(work / "harness.log", "w+") as log:
            harness = fp.current.popen([sys.executable, "-c", POOLED, str(HERE), str(work)], start_new_session=True,
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=log)
            deadline = time.monotonic() + 30
            while said("ready") is None and harness.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            ready = said("ready")
            send(harness.pid, signal.SIGTERM)
            harness.wait(timeout=90)
            log.seek(0)
            err = log.read()[-600:]
        ids = {name: [int(n) for n in said(f"{name}.id").split()]
               for name in ("daemon", "pane", "stubborn", "under_way", "queued") if said(f"{name}.id")}
        try:
            check(ready == "ready" and {"daemon", "pane", "stubborn"} <= set(ids),
                  f"{label}: the harness started all three and its pool: {ids} {err}")
            for name, what in (("daemon", "a daemon under no one, known by the run's mark"),
                               ("pane", "the daemon's child, which dropped the mark"),
                               ("stubborn", "a child that takes no notice of TERM"),
                               ("under_way", "a child whose start was under way at the signal")):
                check(said(name) == "ended",
                      f"{label}: the signal ends {what}, while the pool is waited for: {said(name)} {err}")
            check(said("queued") == "refused",
                  f"{label}: a case still queued at the signal starts nothing: {said('queued')} {err}")
            check(said("told") == "True",
                  f"{label}: and a thread that waits for nothing of its own is told: {said('told')}")
            check(harness.returncode == 128 + signal.SIGTERM,
                  f"{label}: it exits as the signal says: {harness.returncode} {err}")
        finally:
            for pid, start in ids.values():
                fp.signal_identity(pid, start, signal.SIGKILL)


#: An owned suite whose own cleanup does nothing, so what it started is still there at its end.
UNCLEANED = """
import os, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import fixture_processes as fp
fp.stop_marked = lambda *args, **kwargs: {}

def main():
    child = subprocess.Popen(["sleep", "600"], start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (Path(sys.argv[2]) / "left.id").write_text(f"{child.pid} {fp.start_time(child.pid)}")
    return 0

raise SystemExit(fp.owned_main(main))
"""


def test_a_suite_that_leaves_something_fails() -> None:
    """SYRD-1270: `owned_main` looks at what is left after the cleanup, and the suite fails on it."""
    with tempfile.TemporaryDirectory(prefix="syrd1270-left.", ignore_cleanup_errors=True) as raw:
        done = subprocess.run([sys.executable, "-c", UNCLEANED, str(HERE), raw], capture_output=True, text=True,
                              timeout=60)
        pid, start = map(int, (Path(raw) / "left.id").read_text().split())
        try:
            check(done.returncode != 0 and "every process this suite started is gone" in done.stderr
                  and f"{pid} {start} " in done.stderr,
                  f"a passing main with a process left is a failure that names it: {done.returncode} {done.stderr[-500:]}")
            check(gone({"left": [pid, start]}) == [], "and the guardian, kept for it, ends it after the suite")
        finally:
            fp.signal_identity(pid, start, signal.SIGKILL)


GUARDED = """
import subprocess, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import host_state_guard; host_state_guard.install()
import fixture_processes as fp
work, how = Path(sys.argv[2]), sys.argv[3]
# A daemon, as a tmux server is one: forked away from the test, under no one in it. It names itself.
DAEMON = '''
import os, sys, time
if os.fork(): os._exit(0)
os.setsid()
if os.fork(): os._exit(0)
stat = open("/proc/self/stat").read()
open(sys.argv[1], "w").write(f"{os.getpid()} {stat[stat.rfind(')') + 2:].split()[19]} .")
time.sleep(30)
'''

def main():
    subprocess.Popen([sys.executable, "-c", DAEMON, str(work / "daemon")], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).wait()
    named = work / "daemon"
    while not (named.exists() and named.read_text().endswith(".")):
        time.sleep(0.02)
    (work / "ready").touch()
    if how == "is killed":
        time.sleep(30)
    return 0

raise SystemExit(fp.owned_main(main))
"""


def test_a_suite_behind_the_host_state_guard_is_still_owned() -> None:
    """SYRD-1270: the guard refuses the `/proc` entry of anything not under the reader, and python children inherit it.
    The guardian could not see the test, took it for ended and left at once; neither sweep could see a daemon."""
    for how in ("returns", "is killed"):
        with tempfile.TemporaryDirectory(prefix="syrd1270-guarded.", ignore_cleanup_errors=True) as raw:
            work = Path(raw)
            proc = subprocess.Popen([sys.executable, "-c", GUARDED, str(HERE), raw, how], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=(work / "err").open("w"))
            identity = None
            try:
                deadline = time.monotonic() + 60
                while not (work / "ready").exists() and proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                check((work / "ready").exists(), f"the guarded harness started its daemon: {(work / 'err').read_text()[-800:]}")
                identity = [int(part) for part in (work / "daemon").read_text().split()[:2]]
                if how == "is killed":
                    check(fp.start_time(identity[0]) == identity[1], "and it is running when the harness is killed")
                    proc.kill()
                code = proc.wait(timeout=30)
                check(gone({"daemon": identity}) == [], f"behind the guard, a daemon is gone after a test that {how}")
                said = (work / "err").read_text()
                check(code == (-signal.SIGKILL if how == "is killed" else 0) and "REFUSED" not in said,
                      f"and the guard refused the run's own cleanup nothing: {code} {said[-800:]}")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=10)
                if identity:
                    fp.signal_identity(identity[0], identity[1], signal.SIGKILL)


def test_a_child_that_shows_no_mark_is_stopped_with_the_run() -> None:
    """SYRD-1270: started with an environment of its own, as `env -i` does, and as any child just started reads for a
    moment. It is under this process, so the run's end stops it; what was under this process before the run is not."""
    quiet = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    earlier = fp.standin(["sleep", "30"], env={"PATH": os.environ.get("PATH", os.defpath)})
    try:
        with tempfile.TemporaryDirectory(prefix="syrd1270-bare.") as raw:
            with fp.owned(raw):
                bare = subprocess.Popen(["sleep", "30"], env={}, start_new_session=True, **quiet)
                start = fp.start_time(bare.pid)
        try:
            bare.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass  # still running: the check below says so
        check(fp.start_time(bare.pid) != start, "a child that shows no mark is stopped when the run ends")
        check(earlier.poll() is None, "and one that was there before the run is left alone")
    finally:
        fp.signal_identity(earlier.pid, fp.start_time(earlier.pid) or -1, signal.SIGKILL)
        earlier.wait(timeout=10)
        if "bare" in dir() and bare.poll() is None:
            bare.kill()
            bare.wait(timeout=10)


ORPHANED = """
import os, signal, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import fixture_processes as fp
work = Path(sys.argv[2])

def main():
    if sys.argv[3] == "deaf":  # an outer run's TERM does not end it: only the KILL that follows does
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    # A daemon under no one, and its child, which dropped the mark.
    start = ("import subprocess as s, sys; print(s.Popen(['bash', '-c', 'env -i sleep 600 & echo $! > \\"$0\\"; wait',"
             " sys.argv[1]], stdin=s.DEVNULL, stdout=s.DEVNULL, stderr=s.DEVNULL, start_new_session=True).pid)")
    daemon = int(subprocess.run([sys.executable, "-c", start, str(work / "child")], capture_output=True, text=True,
                                check=True).stdout)
    while not ((work / "child").exists() and (work / "child").read_text().endswith(chr(10))):
        time.sleep(0.02)
    named = {"daemon": daemon, "its child": int((work / "child").read_text()), "guardian": fp.current.guardian.pid}
    (work / "ids.new").write_text(chr(10).join(f"{name}={pid} {fp.start_time(pid)}" for name, pid in named.items()))
    (work / "ids.new").rename(work / "ids")
    time.sleep(60)
    return 0

raise SystemExit(fp.owned_main(main))
"""


def test_a_killed_run_reaches_a_daemons_child_that_dropped_the_mark() -> None:
    """SYRD-1270: a killed run has only its guardian, which stopped what carries the mark: a daemon's child without it
    was left. So was everything, when an outer run's cleanup had stopped or killed the guardian along with its test."""
    for how in ("killed", "killed after its guardian was sent SIGTERM", "killed by an outer run it takes no TERM from"):
        outer = how.startswith("killed by an outer run")
        with tempfile.TemporaryDirectory(prefix="syrd1270-orphan.", ignore_cleanup_errors=True) as raw:
            work, ids, harness = Path(raw), {}, None
            try:
                with fp.owned(raw) if outer else contextlib.nullcontext(fp.current) as run:
                    harness = run.popen([sys.executable, "-c", ORPHANED, str(HERE), raw, "deaf" if outer else ""],
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=(work / "err").open("w"))
                    deadline = time.monotonic() + 30
                    while not (work / "ids").exists() and harness.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.02)
                    check((work / "ids").exists(), f"{how}: the harness started: {(work / 'err').read_text()[-600:]}")
                    for line in (work / "ids").read_text().splitlines():
                        name, _, identity = line.partition("=")
                        ids[name] = [int(part) for part in identity.split()]
                    if "SIGTERM" in how:
                        fp.signal_identity(*ids["guardian"], signal.SIGTERM)
                        time.sleep(0.5)
                    if not outer:
                        harness.kill()
                harness.wait(timeout=10)
                still = gone(ids)
                check(still == [], f"{how}: the daemon, its child and the guardian are gone: {still}")
            finally:
                if harness and harness.poll() is None:
                    harness.kill()
                    harness.wait(timeout=10)
                for pid, start in ids.values():
                    fp.signal_identity(pid, start, signal.SIGKILL)


def test_a_process_caught_mid_start_is_looked_for_again() -> None:
    """SYRD-1270: a process in the middle of its `execve` shows no environment, so no mark, for that moment. Looks
    made back to back all fall inside it, and it is left."""
    run_id = "syrd1270-midexec-" + os.urandom(4).hex()
    late = fp.standin(["sleep", "30"], start_new_session=True, env={**os.environ, fp.RUN_ENV: run_id})
    real, first = fp.marked, []

    def hidden_at_first(run: str) -> dict:
        first.append(time.monotonic())
        return {} if first[-1] - first[0] < 0.02 else real(run)

    # SYRD-1302 (Audit): wait until the mark can be read, as the sentinel test does, so a slow start cannot fail it by
    # chance; the hiding below is for the looks made back to back after that.
    deadline = time.monotonic() + 10
    while late.pid not in real(run_id) and time.monotonic() < deadline:
        time.sleep(0.02)
    fp.marked = hidden_at_first
    try:
        with tempfile.TemporaryDirectory(prefix="syrd1270-midexec.") as raw:
            looked = fp.Run(Path(raw))
            looked.id = run_id
            named = looked.sentinel()
            check(any(line.startswith(f"{late.pid} ") for line in named), f"and the sentinel names it: {named}")
            first.clear()
            left = fp.stop_marked(run_id, Path(raw) / "ledger", grace=0.2)
        check(left == {} and fp.start_time(late.pid) is None, f"a process hidden for a moment is still stopped: {left}")
    finally:
        fp.marked = real
        late.kill()
        late.wait(timeout=10)


def test_the_sentinel_names_a_marked_process_the_ledger_missed() -> None:
    """A process the run started without recording it -- a tool's own child -- is named by its mark, and stopped.

    SYRD-1302: the mark of a process just started can be unreadable for a moment (5591 of 6000 starts, measured), and
    longer under load. The read answers empty for the first 0.3 s here, so the gap is always there, and the test waits
    until the mark can be read before it asks the sentinel."""
    real, hidden_until = fp.marked, [0.0]

    def hidden_at_first(run: str) -> dict:
        return {} if time.monotonic() < hidden_until[0] else real(run)

    with tempfile.TemporaryDirectory(prefix="syrd681-sentinel.") as raw:
        with fp.owned(raw) as run:
            stray = subprocess.Popen(["sleep", "30"], start_new_session=True)  # not run.popen: not in the ledger
            start = fp.start_time(stray.pid)
            hidden_until[0] = time.monotonic() + 0.3
            fp.marked = hidden_at_first
            try:
                deadline = time.monotonic() + 10
                while stray.pid not in fp.marked(run.id) and time.monotonic() < deadline:
                    time.sleep(0.02)
                named = run.sentinel()
            finally:
                fp.marked = real
        check(any(line.startswith(f"{stray.pid} {start} ") for line in named),
              f"the sentinel names a marked process the ledger never recorded: {named}")
        stray.wait(timeout=10)
        check(fp.start_time(stray.pid) is None and run.sentinel() == [], "and the run's end stopped it")


def test_the_sentinel_looks_a_third_time_before_it_reports_nothing() -> None:
    """SYRD-1302 (Audit): a mark hidden from the first two looks is found by the third. Counted, not timed: the first two
    reads are hidden, after the test has waited until the mark can be read, so a slow start cannot change the result."""
    real, calls = fp.marked, [0]

    def hidden_for_two_looks(run: str) -> dict:
        calls[0] += 1
        return {} if calls[0] <= 2 else real(run)

    with tempfile.TemporaryDirectory(prefix="syrd1302-looks.") as raw:
        with fp.owned(raw) as run:
            stray = subprocess.Popen(["sleep", "30"], start_new_session=True)  # not run.popen: not in the ledger
            start = fp.start_time(stray.pid)
            deadline = time.monotonic() + 10
            while stray.pid not in real(run.id) and time.monotonic() < deadline:
                time.sleep(0.02)
            fp.marked = hidden_for_two_looks
            try:
                named = run.sentinel()
            finally:
                fp.marked = real
        check(any(line.startswith(f"{stray.pid} {start} ") for line in named),
              f"a mark hidden for two looks is named by the third: {named} after {calls[0]} looks")
        stray.wait(timeout=10)


def test_a_ledger_that_cannot_be_written_never_stops_a_cleanup() -> None:
    """A guardian whose test's directory is already gone still stops what carries the mark."""
    run_id = "syrd681-noledger-" + os.urandom(4).hex()
    marked = fp.standin(["sleep", "30"], start_new_session=True, env={**os.environ, fp.RUN_ENV: run_id})
    deadline = time.monotonic() + 10
    while marked.pid not in fp.marked(run_id) and time.monotonic() < deadline:
        time.sleep(0.02)
    start = fp.start_time(marked.pid)
    try:
        left = fp.stop_marked(run_id, "/nonexistent-syrd681/fixture-processes.ledger", grace=1.0)
    except Exception as exc:  # the failure is this check's, not a crash
        left = {"raised": repr(exc)}
    try:
        marked.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass  # still running: the check below says so, and the run's own end stops it
    check(left == {} and fp.start_time(marked.pid) != start,
          f"with its ledger unwritable, the cleanup still stops the run's marked process: {left}")


def test_identity_not_name() -> None:
    """A pid whose start time does not match is never signalled: a reused number is another process."""
    sleeper = fp.standin(["sleep", "30"])
    try:
        start = fp.start_time(sleeper.pid)
        check(fp.signal_identity(sleeper.pid, start + 1, signal.SIGKILL) is False and fp.start_time(sleeper.pid) == start,
              "a recorded identity whose start time is another's sends nothing")
        check(fp.signal_identity(sleeper.pid, start, signal.SIGKILL) is True, "the exact identity is signalled")
        sleeper.wait(timeout=10)
        check(fp.signal_identity(sleeper.pid, start, signal.SIGKILL) is False, "and once gone, nothing is sent again")
    finally:
        if sleeper.poll() is None:
            sleeper.kill()
            sleeper.wait()


def suite_probe(work: Path) -> int:
    """`--suite-probe DIR`: this suite as an external timeout finds it -- its own run, a decoy, and a harness
    mid-run -- recorded, then waiting to be killed."""
    with fp.owned(work) as run:
        decoy = start_decoy()
        inner = work / "inner"
        inner.mkdir()
        log = open(work / "harness.log", "w")
        harness = start_harness(inner, "hang", log)
        for _ in range(600):
            if (inner / "ids.json").exists():
                break
            time.sleep(0.05)
        ids = json.loads((inner / "ids.json").read_text())
        outer = {"decoy": decoy.pid, "harness": harness.pid, "suite_guardian": run.guardian.pid}
        (work / "probe.json").write_text(json.dumps(
            {**{name: [pid, fp.start_time(pid)] for name, pid in outer.items()}, **{f"inner_{k}": v for k, v in ids.items()}}))
        time.sleep(600)
    return 0


def test_a_killed_suite_leaves_nothing() -> None:
    """Audit on 8f59b613: the suite itself SIGKILLed -- an external timeout -- leaves none of its own processes: not
    its decoy, not a harness mid-run, not anything that harness started, not the suite's guardian."""
    with tempfile.TemporaryDirectory(prefix="syrd681-probe.", ignore_cleanup_errors=True) as raw:
        work = Path(raw)
        probe = fp.current.popen([sys.executable, str(Path(__file__).resolve()), "--suite-probe", str(work)],
                                 start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 60
        while not (work / "probe.json").exists() and probe.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        ids = json.loads((work / "probe.json").read_text()) if (work / "probe.json").exists() else {}
        check({"decoy", "harness", "suite_guardian", "inner_busy", "inner_daemon", "inner_grandchild"} <= set(ids)
              and all(start for _pid, start in ids.values()),
              f"the probe suite started its decoy, a harness, and the harness's fixtures, each by identity: {sorted(ids)}")
        os.kill(probe.pid, signal.SIGKILL)
        probe.wait(timeout=10)
        left = gone(ids)
        check(left == [], f"the suite SIGKILLed: every process it owned, outer and inner, is gone: still alive {left}")


def main() -> int:
    if sys.argv[1:2] == ["--suite-probe"]:
        return suite_probe(Path(sys.argv[2]))
    # This suite owns what it starts, like any other (Audit on 8f59b613): its decoys, harnesses and sleepers die with
    # it however it ends, and are proved gone at the end.
    with tempfile.TemporaryDirectory(prefix="syrd681-suite.") as own:
        with fp.owned(own) as run:
            _run_cases()
        left = run.sentinel()
    check(left == [], f"every process this suite started is gone, by pid and start time: {left}")
    print(f"fixture_processes_test: {CHECKS} checks ok")
    return 0


def _run_cases() -> None:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()


if __name__ == "__main__":
    raise SystemExit(main())
