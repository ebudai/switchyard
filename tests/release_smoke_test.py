#!/usr/bin/env python3
"""SYRD-854: the release smoke proves a release's served board and listener before a deploy switches to it.

bceacabf crash-looped syrd's listener 31 s after deploy-release, which exited 0. Every check before it ran the code
from the repository root, where `scripts.ticket_board` imports; the served processes run from the release's
`scripts/`, where it does not.

1. `scripts/release_smoke.py` on releases archived from this repository:
   - bceacabf: NOT READY, naming its function-level `scripts.ticket_board` imports;
   - HEAD: READY. Every step ran: the imports, the throwaway board, the dry runs of the declared workflow and of
     each composer, and the listener's Publisher outcome and claimed notice;
   - HEAD with such an import behind an ImportError handler that re-raises, which the import check leaves to the
     handler: NOT READY at the configure_workflow dry run, with "No module named 'scripts'";
   - HEAD whose Publisher fails before it records anything: the listener logs "was not recorded", which is no
     outcome: NOT READY;
   - HEAD whose listener never claims a notice: the Publisher's outcome alone is not READY;
   - HEAD whose deploy process-binding check cannot reach a process outside every pane (SYRD-932: sapi's preview
     said READY and its deploy rolled back on that check): NOT READY at that step, before any dry run;
   - HEAD whose shell guard answers agy `{}`, as f05a1b37's did (SYRD-890: agy 1.5.17 denies every tool call on an
     answer without a decision): NOT READY, before any board is built.
2. Root's entries, through a stand-in for `runuser` that runs the same argv as this account: `run_as` reads the
   declared workflow as `postgres` and starts the smoke as the owner with `python3 -I`; `for_tenant` takes the
   database and interpreter from the tenant's board unit; with no declared workflow, any project name is READY on
   the release's example; a smoke killed outright leaves no process, and one told to stop also removes its
   directory, even told to as it makes a child it does not yet hold (SYRD-1335); `preview` turns NOT READY into the reason the dry run is
   not ready, and passes a tenant already on the release. preview-upgrade's `_finish_upgrade` (driven through
   upgrade_phases_boundary_test's stand-ins) asks it on root's pinned dry run only, and fails on its reason.
3. The deploy's watch (`tenant_release_deploy.listener_holds`): a listener that stays up and logged LISTEN
   established holds; one that restarts, or stays up without LISTEN, does not.
4. SYRD-866, the live board's stages (tests/fixtures/syrd866_workflows: sapi's, mefp's and syrd's declared workflows
   and live stages, read from their boards): 79280dab's own smoke refuses sapi's, which has no `inspection`, as
   sapi's preview-upgrade did; on HEAD all three are READY. A workflow that omits a stage its live board has is
   still refused, a default stage or one the throwaway board never had, and root's entry reads the live stages.
   SYRD-867: one that removes a live stage explicitly, as an operator does, is not refused for omitting it; an empty
   live stage list, from root's read or from --stages, is NOT READY, naming the database or the file.
"""

from __future__ import annotations

import live_boundary  # noqa: E402

live_boundary.isolate()  # no live home, pane store or runtime directory, here or in a child (SYRD-819)

import getpass
import json
import shutil
import signal
import subprocess
import fixture_processes  # SYRD-1252: the stand-ins are started through it
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from scripts import release_smoke, tenant_release_deploy  # noqa: E402

BROKEN = "bceacabfeb57f42d5dd5b5de85daae07d0663952"  # the release that crash-looped syrd's listener
BASE = "79280dab3b326d41ae1048464516b4fe2b8c35ea"  # the release sapi's preview-upgrade found NOT READY (SYRD-866)
FIXTURES = ROOT / "tests" / "fixtures" / "syrd866_workflows"
#: How long the smoke waits on a listener this suite broke, in place of the smoke's own 180 s: such a listener never
#: does what is awaited, so the whole wait passes, twice (SYRD-1112). The release's own guard is checked below.
BROKEN_LISTENER_SECONDS = 60.0
CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def archive(commit: str, into: Path) -> Path:
    into.mkdir(parents=True)
    subprocess.run(f"git -C {ROOT} archive {commit} scripts examples | tar -C {into} -x", shell=True, check=True)
    return into


def workflow() -> dict:
    cfg = json.loads((ROOT / "examples/workflows/inspection.json").read_text())
    cfg["project"] = "cerulean"
    return cfg


def smoke(release: Path) -> tuple[list[str], list[str]]:
    said: list[str] = []
    problems = release_smoke.smoke(release, project="cerulean", document=workflow(), say=said.append)
    return problems, said


def edit(path: Path, before: str, after: str) -> None:
    text = path.read_text()
    check(text.count(before) == 1, f"{path.name} holds `{before.strip()}` once")
    path.write_text(text.replace(before, after))


def test_releases(tmp: Path) -> Path:
    problems, said = smoke(archive(BROKEN, tmp / "broken"))
    joined = "\n".join(problems)
    check(problems and "publisher_stage.py:254 imports scripts.ticket_board.research_stage, and 'scripts' does not "
          "import in the release layout" in joined and "research_stage.py:227" in joined,
          f"bceacabf is NOT READY, naming its function-level scripts.ticket_board imports: {joined[:1500]}")

    head = archive("HEAD", tmp / "head")
    problems, said = smoke(head)
    check(not problems, f"HEAD is READY: {problems}")
    said = []
    problems = release_smoke.smoke(head, project="audit854", document=None, say=said.append)
    check(not problems and any("whose board is 'cerulean'" in line for line in said),
          f"with no declared workflow, any --project is READY on the example, under the example's own name: "
          f"{problems} {said}")
    for step in ("imports from the release layout", "answers agy's pre-tool calls with a decision agy reads",
                 "built from the release's schema, migrations and grants",
                 "the release's board serves",
                 "the deploy's process-binding check passes from here: ticket-board process binding refused an "
                 "unregistered process as expected (HTTP/1.1 403 Forbidden)",
                 "configure_workflow dry-runs the declared workflow",
                 "with the documentation gate", "with the Router", "with the Publisher", "with the research stage",
                 "with the plan gate", "its Publisher recorded", "claimed and routed the notice", "still running"):
        check(any(step in line for line in said), f"and the smoke said it ran this step ({step}): {said}")

    silent = tmp / "silent"  # SYRD-890: f05a1b37's guard, which answered agy {} and so denied every tool call
    shutil.copytree(head, silent)
    edit(silent / "scripts/ticket-board-shell-guard",
         """        sys.stdout.write('{"decision": "allow"}\\n')""", """        sys.stdout.write("{}\\n")""")
    problems, said = smoke(silent)
    joined = "\n".join(problems)
    check("answers agy's run_command call" in joined and "with '{}'" in joined and "needs decision 'allow'" in joined
          and not any("built from the release's schema" in line for line in said),
          f"a guard that answers agy without a decision is NOT READY, before any board is built: {joined[:1500]}")

    unreachable = tmp / "unreachable"  # SYRD-932: what sapi's deploy met after its restart, met here instead
    shutil.copytree(head, unreachable)
    edit(unreachable / "scripts/ticket-board-socket-smoke",
         "    answer = claim_from_orphan(socket_path, deadline)\n",
         "    return 'unreachable the smoke test: no way out of the pane', ''\n")
    problems, said = smoke(unreachable)
    joined = "\n".join(problems)
    check("the deploy's process-binding check fails from here, so it would fail after the deploy's restart" in joined
          and "could not reach a process outside every pane" in joined and "no way out of the pane" in joined
          and not any("configure_workflow" in line for line in said),
          f"a check that cannot reach a stranger is NOT READY here, before any dry run: {joined[:1500]}")

    swallowed = tmp / "swallowed"  # SYRD-1063: `from scripts` inside `except Exception:` was silently skipped
    shutil.copytree(head, swallowed)
    edit(swallowed / "scripts/ticket_board/complexity_session.py",
         "        cfg_path = _project_config_path(project, env)\n",
         "        from scripts import team_launcher as launcher\n"
         "        cfg_path = launcher._resolve_switchyard_project(project).config_path\n")
    problems, said = smoke(swallowed)
    joined = "\n".join(problems)
    check("complexity_session.py:" in joined and "imports scripts, and 'scripts' does not import in the release layout"
          in joined and not said,
          f"a `from scripts` import hidden inside `except Exception:` is NOT READY in step 1: {joined[:1500]}")

    reraised = tmp / "reraised"
    shutil.copytree(head, reraised)
    edit(reraised / "scripts/ticket_board/publisher_stage.py",
         "        from .research_stage import PUBLISHER_FINDING_ACTIONS\n",
         "        try:\n            from scripts.ticket_board.research_stage import PUBLISHER_FINDING_ACTIONS\n"
         "        except ImportError:\n            raise\n")
    problems, said = smoke(reraised)
    joined = "\n".join(problems)
    check("publisher_stage.py:" in joined and "imports scripts.ticket_board.research_stage" in joined and not said,
          f"a `from scripts` import with no fallback in `except ImportError:` is NOT READY in step 1: {joined[:1500]}")

    dynamic = tmp / "dynamic"
    shutil.copytree(head, dynamic)
    edit(dynamic / "scripts/ticket_board/publisher_stage.py",
         "        from .research_stage import PUBLISHER_FINDING_ACTIONS\n",
         "        import importlib\n"
         "        PUBLISHER_FINDING_ACTIONS = importlib.import_module('scripts.ticket_board.research_stage').PUBLISHER_FINDING_ACTIONS\n")
    problems, said = smoke(dynamic)
    joined = "\n".join(problems)
    check("configure_workflow's dry run of the declared workflow with the Publisher failed" in joined
          and "No module named 'scripts'" in joined and "imports from the release layout" in said[0],
          f"an import the static check cannot see fails the served board's dry run instead: {joined[:1500]}")

    unrecorded = tmp / "unrecorded"
    shutil.copytree(head, unrecorded)
    publisher = unrecorded / "scripts/ticket_board/publisher.py"
    text = publisher.read_text()
    marker = "def publish_ticket("
    start = text.index(marker)
    body = text.index('"""', text.index('"""', start) + 3) + 3  # after the function's docstring
    publisher.write_text(text[:body] + "\n    raise RuntimeError('the smoke test: this Publisher records nothing')\n"
                         + text[body:])
    with mock.patch.object(release_smoke, "LISTENER_SECONDS", BROKEN_LISTENER_SECONDS):
        problems, said = smoke(unrecorded)
    joined = "\n".join(problems)
    check("did not establish LISTEN and record a Publisher outcome" in joined and "was not recorded" in joined
          and "No module named" not in joined,
          f"a Publisher that records nothing is no outcome: the listener's pass is NOT READY: {joined[-1500:]}")

    unclaimed = tmp / "unclaimed"
    shutil.copytree(head, unclaimed)
    edit(unclaimed / "scripts/ticket_board/notify_listener.py",
         "    def _claim_notification(self, conn: Any) -> tuple[int, str, str, str, str, int] | None:\n",
         "    def _claim_notification(self, conn: Any) -> tuple[int, str, str, str, str, int] | None:\n"
         "        return None  # the smoke test: this listener never claims a notice\n")
    with mock.patch.object(release_smoke, "LISTENER_SECONDS", BROKEN_LISTENER_SECONDS):
        problems, said = smoke(unclaimed)
    joined = "\n".join(problems)
    check("its Publisher recorded" in "\n".join(said) and "did not claim and route the notice" in joined,
          f"a Publisher outcome without the notice claimed is NOT READY: {joined[-1500:]}")
    return head


def scratch_processes(scratch: str) -> list[str]:
    """Every process whose command line names the smoke's directory."""
    found = []
    for entry in Path("/proc").iterdir():
        try:
            line = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if entry.name.isdigit() and scratch in line:
            found.append(f"{entry.name}: {line[:160]}")
    return found


def contents(scratch: str | Path) -> str:
    """What is in a smoke's directory that is still there, for the failure that found it (SYRD-1335)."""
    root = Path(scratch)
    if not root.exists():
        return "gone"
    names = sorted(f"{path.relative_to(root)}{'/' if path.is_dir() else ''}" for path in root.rglob("*"))
    return f"{len(names)} entries: {', '.join(names[:60])}"


def test_killed(head: Path) -> None:
    """A smoke that is killed leaves no cluster, board or listener running; one told to stop, or whose parent (root's
    `runuser`, when `run_as` gives up) is killed, cleans up."""
    import shlex
    import signal
    import time

    # A release whose listener never gets going: left alone, the smoke would wait out its listener's hang guard, so
    # one gone within seconds of its parent was stopped by that death, not by finishing.
    check(release_smoke.LISTENER_SECONDS > 90, "the listener's hang guard outlasts the 60 s this test waits")
    hanging = head.parent / "hanging"
    if not hanging.exists():
        shutil.copytree(head, hanging)
        edit(hanging / "scripts/ticket_board/notify_listener.py", "def main(argv: list[str] | None = None) -> int:\n",
             "def main(argv: list[str] | None = None) -> int:\n    time.sleep(10 ** 6)  # the smoke test: it hangs\n")
    for sig in (signal.SIGKILL, signal.SIGTERM, "parent"):
        # "parent": a shell stands where runuser does, and is killed outright.
        argv = [sys.executable, "-I", "-B", str(ROOT / "scripts" / "release_smoke.py"), "--release",
                str(hanging if sig == "parent" else head), "--project", "audit854"]
        child = subprocess.Popen(argv if sig != "parent" else ["sh", "-c", shlex.join(argv) + "; :"],
                                 stdout=subprocess.PIPE, text=True)
        scratch = ""
        for line in child.stdout:
            if line.startswith("release smoke: working in "):
                scratch = line.split(" in ", 1)[1].strip()
            if "the release's board serves" in line:
                break
        check(scratch and scratch_processes(scratch), f"the smoke's cluster and board run in {scratch}")
        child.send_signal(signal.SIGKILL if sig == "parent" else sig)
        child.wait(timeout=120)
        deadline = time.monotonic() + 60  # well inside the listener's hang guard (release_smoke.LISTENER_SECONDS)
        while (scratch_processes(scratch) or (sig == "parent" and Path(scratch).exists())) \
                and time.monotonic() < deadline:
            time.sleep(0.5)
        left = scratch_processes(scratch)
        name = sig if sig == "parent" else sig.name
        check(not left, f"killed ({name}), the smoke leaves nothing running: {left}")
        if sig == signal.SIGTERM:
            check(child.returncode == 143 and not Path(scratch).exists(),
                  f"told to stop, it stops its processes and removes its directory: {child.returncode}; "
                  f"{scratch} holds {contents(scratch)}")
        if sig == "parent":
            check(not Path(scratch).exists(),
                  f"its parent killed, it stops its processes and removes its directory: {contents(scratch)}")
        shutil.rmtree(scratch, ignore_errors=True)


def test_killed_between_fork_and_exec(tmp: Path) -> None:
    """SYRD-991: a smoke killed after it forks a child but before that child arms its death signal left the child
    to another parent, and the signal it then armed never came: the stranger board ran on under PID 1. The child
    looks again once armed, and ends.

    A stand-in smoke starts a child through the smoke's own `start`, whose last step before exec waits until the
    stand-in is killed and only then arms -- the kill always lands in that window."""
    import os
    import signal
    import time

    scratch = tmp / "syrd991-late"
    scratch.mkdir()
    stand_in = f"""
import os, sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from scripts import release_smoke as smoke
scratch = Path({str(scratch)!r})
real = smoke._dies_with_parent
def late(sig):
    arm, me = real(sig), os.getpid()  # built here, before the fork, as `start` builds it
    def armed_late():
        (scratch / "forked").write_text(str(os.getpid()))
        while os.getppid() == me:
            time.sleep(0.01)
        (scratch / "orphaned").write_text(str(os.getppid()))
        arm()
    return armed_late
smoke._dies_with_parent = late
smoke.start([sys.executable, "-c", "import time; time.sleep(300)", str(scratch / "sleeper")], env=dict(os.environ),
            cwd=scratch, log=scratch / "sleeper.log")
"""
    smoke = subprocess.Popen([sys.executable, "-I", "-B", "-c", stand_in], preexec_fn=fixture_processes.child_dies_with_this_process(signal.SIGTERM), stdin=subprocess.DEVNULL)  # SYRD-1252: its finally runs on SIGTERM
    def running(pid: int) -> str:
        """The child's command line while it runs -- the stand-in's before its exec, the sleeper's after -- and ""
        once it is gone or a zombie: decided by the child itself, never by a name only its exec would show (Audit)."""
        try:
            stat = (Path("/proc") / str(pid) / "stat").read_text()
            line = (Path("/proc") / str(pid) / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            return ""
        return line if stat.rsplit(")", 1)[-1].split()[0] != "Z" and str(scratch) in line else ""

    child = 0
    try:
        deadline = time.monotonic() + 60
        while not child and smoke.poll() is None and time.monotonic() < deadline:
            written = (scratch / "forked").read_text() if (scratch / "forked").exists() else ""
            child = int(written) if written.isdigit() else 0
            time.sleep(0.05)
        check(child, f"the stand-in forked its child: {smoke.poll()}")
        smoke.kill()
        smoke.wait(timeout=60)
        deadline = time.monotonic() + 20
        while (not (scratch / "orphaned").exists() or running(child)) and time.monotonic() < deadline:
            time.sleep(0.2)
        check((scratch / "orphaned").exists(), "the kill landed before the child armed: it was already orphaned")
        left = running(child)
        check(not left, f"killed between the fork and the exec, the smoke leaves nothing running: {child}: {left}")
    finally:
        if smoke.poll() is None:
            smoke.kill()
        if child and running(child):
            try:
                os.kill(child, signal.SIGKILL)
            except OSError:
                pass
        for entry in scratch_processes(str(scratch / "sleeper")):
            try:
                os.kill(int(entry.split(":", 1)[0]), signal.SIGKILL)
            except OSError:
                pass


def test_killed_during_cleanup(tmp: Path, head: Path) -> None:
    """SYRD-1236: a SIGTERM arriving while `smoke()` is already in its `finally` cleanup must not abort
    cleanup before `cluster.stop()` and `shutil.rmtree(scratch)` finish; the process still exits 143."""
    import os
    import signal
    import time

    marker = tmp / "syrd1236-cleanup"
    marker.mkdir()
    stand_in = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from scripts import release_smoke as smoke
marker = Path({str(marker)!r})
real_stop = smoke.Cluster.stop
def slow_stop(self):
    (marker / "cleaning").write_text(str(self.data.parent))
    deadline = time.monotonic() + 30
    while not (marker / "sent").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    real_stop(self)
smoke.Cluster.stop = slow_stop
def fail_fast(_cluster, _release):
    raise smoke.NotReady("forced cleanup")
smoke.build_board = fail_fast
raise SystemExit(smoke.main(["--release", {str(head)!r}, "--project", "audit1236"]))
"""
    child = subprocess.Popen([sys.executable, "-I", "-B", "-c", stand_in],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    scratch = ""
    try:
        deadline = time.monotonic() + 60
        while not (marker / "cleaning").exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        check((marker / "cleaning").exists(), f"smoke entered cleanup (poll={child.poll()})")
        scratch = (marker / "cleaning").read_text().strip()
        check(scratch and Path(scratch).exists(), f"scratch dir exists during cleanup: {scratch!r}")
        child.send_signal(signal.SIGTERM)
        time.sleep(0.2)  # let SIGTERM be delivered while inside Cluster.stop()
        (marker / "sent").write_text("1")
        child.wait(timeout=60)
        check(child.returncode == 143, f"SIGTERM during cleanup exits 143: rc={child.returncode}")
        check(not Path(scratch).exists(), f"SIGTERM during cleanup removes scratch dir {scratch}: {contents(scratch)}")
        left = scratch_processes(scratch)
        check(not left, f"SIGTERM during cleanup leaves no processes: {left}")
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)
        if scratch:
            for entry in scratch_processes(scratch):
                try:
                    os.kill(int(entry.split(":", 1)[0]), signal.SIGKILL)
                except OSError:
                    pass
            shutil.rmtree(scratch, ignore_errors=True)


def test_strays(tmp: Path) -> None:
    """SYRD-1335: the clean-up's last step ends what was started under the smoke and still runs -- asked first, killed
    if it ignores that, its own children with it -- and nothing that ran before the smoke did."""
    import os
    import signal
    import time

    def running(pid: int) -> bool:
        try:
            return (Path("/proc") / str(pid) / "stat").read_text().rsplit(")", 1)[-1].split()[0] != "Z"
        except OSError:
            return False

    def ended(process: subprocess.Popen) -> int | None:
        try:
            return process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            return None

    mine = fixture_processes.standin(["sleep", "300"])
    before = release_smoke._descendants()
    asked = tmp / "syrd1335-asked"
    polite = fixture_processes.standin(
        [sys.executable, "-c", "import signal, sys, time; from pathlib import Path\n"
         f"signal.signal(signal.SIGTERM, lambda *_: (Path({str(asked)!r}).write_text('asked'), sys.exit(0)))\n"
         "print(flush=True); time.sleep(300)"], stdout=subprocess.PIPE, text=True)
    deaf = fixture_processes.standin(
        [sys.executable, "-c", "import signal, subprocess, time\n"
         "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
         "print(subprocess.Popen(['sleep', '60'], stdout=subprocess.DEVNULL).pid, flush=True); time.sleep(60)"],
        stdout=subprocess.PIPE, text=True)
    polite.stdout.readline()
    below = int(deaf.stdout.readline())
    check(mine.pid in before and running(below), f"the stand-ins run: {mine.pid} {polite.pid} {deaf.pid} {below}")
    try:
        with mock.patch.object(release_smoke, "CLEANUP_SECONDS", 2.0):
            release_smoke._stop_strays(before)
        check(ended(polite) == 0 and asked.exists(), f"a stray is asked to stop first: {polite.returncode}")
        check(ended(deaf) == -signal.SIGKILL, f"one that ignores that is killed: {deaf.returncode}")
        deadline = time.monotonic() + 10
        while running(below) and time.monotonic() < deadline:
            time.sleep(0.05)
        check(not running(below), f"and so is what it had started: {below}")
        check(mine.poll() is None, f"what ran before the smoke is not its to stop: {mine.returncode}")
    finally:
        if running(below):
            os.kill(below, signal.SIGKILL)
        for process in (mine, polite, deaf):
            process.kill()
            process.wait(timeout=10)


def test_stopped_while_a_child_is_made(tmp: Path, head: Path) -> None:
    """SYRD-1335: a SIGTERM that lands while a child is being made -- it runs, and the smoke does not have it yet --
    left that child running through the clean-up. The board made then made its directory again; the postmaster kept
    running while its data was removed.

    The stand-in is the real smoke. "board": the second child `start` makes, the board the process-binding check
    asks, stops the smoke from between its fork and its exec, and the directory's removal then waits for a child
    still running to do what it would. "cluster": the smoke is stopped while it waits for the postmaster."""
    import os
    import signal
    import time

    def stopped_at_once(line: str) -> None:
        if line.startswith("release smoke: working in "):
            made.append(line.split(" in ", 1)[1])
            raise SystemExit(143)

    made: list[str] = []
    try:
        release_smoke.smoke(head, project="audit1335", document=None, say=stopped_at_once)
    except SystemExit:
        pass
    try:
        check(made and not Path(made[0]).exists(),
              f"stopped as it names its directory, it removes it: {made} {made and contents(made[0])}")
    finally:
        for left_over in made:
            shutil.rmtree(left_over, ignore_errors=True)

    for case in ("board", "cluster"):
        marker = tmp / f"syrd1335-{case}"
        marker.mkdir()
        stand_in = f"""
import os, signal, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
sys.path.insert(0, {str(ROOT / "tests")!r})
from scripts import release_smoke as smoke
from release_smoke_test import scratch_processes
marker, case = Path({str(marker)!r}), {case!r}
real_start, real_arm, real_remove, real_run = smoke.start, smoke._dies_with_parent, smoke._remove_scratch, subprocess.run
started = []
def stopping_arm(sig, parent=None):
    arm = real_arm(sig, parent)
    def armed():
        arm()
        (marker / "made").write_text(str(os.getpid()))
        os.kill(os.getppid(), signal.SIGTERM)
        # Before its exec until the directory is removed, so what it does then is not a matter of which is quicker.
        deadline = time.monotonic() + 30
        while not (marker / "removed").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
    return armed
def start(argv, **kwargs):
    started.append(argv)
    if case != "board" or len(started) != 2:
        return real_start(argv, **kwargs)
    smoke._dies_with_parent = stopping_arm
    try:
        return real_start(argv, **kwargs)
    finally:
        smoke._dies_with_parent = real_arm
def run(argv, *args, **kwargs):
    if case == "cluster" and argv[0] == "pg_isready" and not (marker / "made").exists():
        (marker / "made").write_text("pg_isready")
        signal.raise_signal(signal.SIGTERM)
    return real_run(argv, *args, **kwargs)
def running(pid):
    try:
        return (Path("/proc") / pid / "stat").read_text().rsplit(")", 1)[-1].split()[0] != "Z"
    except OSError:
        return False
def remove(scratch, **kwargs):
    (marker / "scratch").write_text(str(scratch))
    own = str(os.getpid())
    made = (marker / "made").read_text()
    left = [line for line in scratch_processes(str(scratch))
            if running(line.split(":", 1)[0]) and line.split(":")[0] != own]
    if made.isdigit() and running(made):
        left.append(made + ": the child made as the smoke was stopped")
    (marker / "running").write_text("\\n".join(left))
    real_remove(scratch, **kwargs)
    (marker / "removed").write_text("1")
    deadline = time.monotonic() + 30
    while made.isdigit() and running(made) and not scratch.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
smoke.start, smoke._remove_scratch, smoke.subprocess.run = start, remove, run
raise SystemExit(smoke.main(["--release", {str(head)!r}, "--project", "audit1335"]))
"""
        child = subprocess.Popen([sys.executable, "-I", "-B", "-c", stand_in], stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True,
                                 preexec_fn=fixture_processes.child_dies_with_this_process(signal.SIGTERM))
        scratch = ""
        try:
            said, errors = child.communicate(timeout=300)
            check((marker / "made").exists() and (marker / "scratch").exists(),
                  f"{case}: the smoke was stopped as its child was made: {said[-1500:]} {errors[-1500:]}")
            scratch = (marker / "scratch").read_text()
            check(child.returncode == 143, f"{case}: and exits 143: {child.returncode} {errors[-1500:]}")
            check(not Path(scratch).exists(), f"{case}: and leaves no directory: {scratch} holds {contents(scratch)}")
            left = (marker / "running").read_text()
            check(not left, f"{case}: stopped, it stops every process before it removes its directory: {left}")
            deadline = time.monotonic() + 30
            while scratch_processes(scratch) and time.monotonic() < deadline:
                time.sleep(0.2)
            check(not scratch_processes(scratch), f"{case}: and no process: {scratch_processes(scratch)}")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            if scratch:
                for entry in scratch_processes(scratch):
                    try:
                        os.kill(int(entry.split(":", 1)[0]), signal.SIGKILL)
                    except OSError:
                        pass
                shutil.rmtree(scratch, ignore_errors=True)


def test_cleanup_waits_for_slow_child(tmp: Path, head: Path) -> None:
    """SYRD-1264: when stopped, the smoke retries removing its scratch directory while a
    stopping child is still writing there, and reports the path on stderr if removal still fails."""
    import io
    import os
    import signal
    import time

    marker = tmp / "syrd1264-slow-child"
    marker.mkdir()
    stand_in = f"""
import subprocess, sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from scripts import release_smoke as smoke
marker = Path({str(marker)!r})
real_stop = smoke.Cluster.stop
def stop_with_slow_child(self):
    real_stop(self)
    (marker / "scratch").write_text(str(self.data.parent))
    # Simulate a stopping cluster child that keeps writing into scratch/pg for ~0.5s after postmaster exits.
    subprocess.Popen([
        sys.executable, "-c",
        "import pathlib, sys, time; p = pathlib.Path(sys.argv[1]); end = time.monotonic() + 0.5\\n"
        "i = 0\\n"
        "while time.monotonic() < end:\\n"
        "    try:\\n"
        "        (p / f'late-{{i}}').write_text('x')\\n"
        "    except OSError:\\n"
        "        break\\n"
        "    i += 1\\n",
        str(self.data),
    ])
    # SYRD-1291: the cleanup starts only once the writer is writing, so the order is given, not hoped for.
    deadline = time.monotonic() + 10
    while not (self.data / "late-0").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
smoke.Cluster.stop = stop_with_slow_child
def wait_for_term(_cluster, _release):
    (marker / "ready").write_text("1")
    time.sleep(60)
smoke.build_board = wait_for_term
raise SystemExit(smoke.main(["--release", {str(head)!r}, "--project", "audit1264"]))
"""
    child = subprocess.Popen([sys.executable, "-I", "-B", "-c", stand_in],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    scratch = ""
    try:
        deadline = time.monotonic() + 60
        while not (marker / "ready").exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        check((marker / "ready").exists(), f"smoke started cluster before SIGTERM (poll={child.poll()})")
        child.send_signal(signal.SIGTERM)
        child.wait(timeout=60)
        scratch = (marker / "scratch").read_text().strip() if (marker / "scratch").exists() else ""
        check(scratch, f"smoke recorded scratch dir during stop: rc={child.returncode}")
        check(child.returncode == 143, f"SIGTERM with slow-ending child exits 143: rc={child.returncode}")
        check(not Path(scratch).exists(), f"scratch dir is removed after slow-ending child exits: {scratch}")
        left = scratch_processes(scratch)
        check(not left, f"no processes left referencing {scratch}: {left}")
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)
        if scratch:
            for entry in scratch_processes(scratch):
                try:
                    os.kill(int(entry.split(":", 1)[0]), signal.SIGKILL)
                except OSError:
                    pass
            shutil.rmtree(scratch, ignore_errors=True)

    # If the directory still cannot be removed by the deadline, make one ignore_errors=True pass and report it on stderr.
    stuck = tmp / "syrd1264-stuck"
    stuck.mkdir()
    stderr = io.StringIO()
    rmtree_calls: list[bool] = []

    def fake_rmtree(_path: object, ignore_errors: bool = False) -> None:
        rmtree_calls.append(ignore_errors)
        if not ignore_errors:
            raise OSError("Directory not empty")

    with mock.patch.object(shutil, "rmtree", side_effect=fake_rmtree), \
            mock.patch.object(sys, "stderr", stderr):
        release_smoke._remove_scratch(stuck, timeout=0.1)
    err = stderr.getvalue()
    check(rmtree_calls and rmtree_calls[-1] is True and not any(rmtree_calls[:-1]),
          f"final cleanup pass uses ignore_errors=True after retrying without it: {rmtree_calls!r}")
    check(str(stuck) in err and "Directory not empty" in err,
          f"unremovable scratch dir is reported with its path on stderr: {err!r}")

    # SYRD-1272: when one subfolder cannot be removed, the final pass removes everything else and still reports it.
    partial = tmp / "syrd1272-partial"
    partial.mkdir()
    for name in ("a", "b", "c", "locked", "d", "e", "f"):
        (partial / name).mkdir()
        (partial / name / "file").write_text("x")
    (partial / "locked").chmod(0o500)
    stderr = io.StringIO()
    try:
        with mock.patch.object(sys, "stderr", stderr):
            release_smoke._remove_scratch(partial, timeout=0.1)
        left_dirs = sorted(p.name for p in partial.iterdir())
        err = stderr.getvalue()
        check(left_dirs == ["locked"],
              f"one locked folder of seven leaves only the locked folder: left={left_dirs!r}")
        check(str(partial) in err and "release smoke: could not remove " in err,
              f"partial removal is reported with its path on stderr: {err!r}")
    finally:
        if (partial / "locked").exists():
            (partial / "locked").chmod(0o700)
        shutil.rmtree(partial, ignore_errors=True)

    # SYRD-1291: when the final pass removes everything, nothing is reported on stderr.
    clean = tmp / "syrd1291-clean"
    clean.mkdir()
    (clean / "file").write_text("x")
    real_rmtree = shutil.rmtree

    def rmtree_refuses_unless_forced(path: object, ignore_errors: bool = False) -> None:
        if not ignore_errors:
            raise OSError("Directory not empty")
        real_rmtree(path, ignore_errors=True)

    stderr = io.StringIO()
    with mock.patch.object(shutil, "rmtree", side_effect=rmtree_refuses_unless_forced), \
            mock.patch.object(sys, "stderr", stderr):
        release_smoke._remove_scratch(clean, timeout=0.1)
    check(not clean.exists(), f"a directory the final pass can clear is removed: {clean}")
    check("could not remove" not in stderr.getvalue(),
          f"a clean final pass prints nothing on stderr: {stderr.getvalue()!r}")


class Runuser:
    """`runuser`, as the stand-in for root's: the postgres read answers the declared workflow; the owner's run is
    the same argv, run as this account."""

    def __init__(self, declared: str, stages: list[str] | None = None):
        self.declared, self.calls = declared, []
        self.stages = [s["name"] for s in json.loads(declared)["stages"]] if stages is None and declared else stages

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if argv[:4] == ["runuser", "-u", "postgres", "--"]:
            if "ticket_board.workflow_stages" in argv[-1]:
                return subprocess.CompletedProcess(argv, 0, "".join(f"{name}\n" for name in self.stages or []), "")
            return subprocess.CompletedProcess(argv, 0, self.declared, "")
        assert argv[:4] == ["runuser", "-u", getpass.getuser(), "--"], argv
        return subprocess.run(argv[4:], capture_output=True, text=True, timeout=kwargs.get("timeout"))


def test_root_entries(tmp: Path, head: Path) -> None:
    from scripts.ticket_board.project_provision import build_plan, render_board_unit

    plan = build_plan(project="cerulean", owner_user=getpass.getuser(), owner_home=tmp / "owner",
                      board_root=tmp / "owner" / "board", port=29118, commit_git_dir=tmp / "cache.git",
                      asset_dir=tmp / "assets", frame_dir=tmp / "frames")
    template = tmp / "cerulean-ticket-board.service"
    template.write_text(render_board_unit(plan))
    status = SimpleNamespace(provisioned_system_unit=template, owner_user=getpass.getuser(), unchanged=False,
                             target_sha="e" * 40)
    said: list[str] = []
    runner = Runuser(json.dumps(workflow()))
    problems = release_smoke.for_tenant(status, "cerulean", head, runner=runner, say=said.append)
    owner_run = runner.calls[-1]
    check(not problems and owner_run[4:6] == ["env", "-i"] and "-I" in owner_run and "--workflow" in owner_run
          and owner_run[owner_run.index("--release") + 1] == str(head),
          f"root's entry runs the smoke as the owner with python -I on the tenant's declared workflow: {problems} "
          f"{owner_run}")
    read = runner.calls[0]
    check(read[:6] == ["runuser", "-u", "postgres", "--", "env", "-i"] and "cerulean_ticket_board" in read
          and "SELECT document::text FROM ticket_board.workflow_configuration" in read,
          f"the declared workflow is read from the database the board unit names, as postgres: {read}")
    check(any(line.startswith("switchyard: release smoke: ") for line in said), f"and relays what it ran: {said}")
    silent = Runuser(json.dumps(workflow()))
    silent_run = lambda argv, **kwargs: (subprocess.CompletedProcess(argv, 0, "", "") if argv[2] != "postgres"  # noqa
                                         else silent(argv, **kwargs))
    problems = release_smoke.for_tenant(status, "cerulean", head, runner=silent_run, say=said.append)
    check(problems and "never said READY" in problems[0],
          f"a smoke that exits 0 without saying READY proved nothing: NOT READY: {problems}")

    # SYRD-1272: root's entry relays a cleanup-failure line from stderr without changing the verdict.
    ready_left_dir = Runuser(json.dumps(workflow()))
    left_msg = "release smoke: could not remove /tmp/sy-smoke-left: [Errno 39] Directory not empty"
    ready_left_run = lambda argv, **kwargs: (  # noqa
        subprocess.CompletedProcess(argv, 0, "release smoke: working in /tmp/sy-smoke-left\nrelease smoke: READY\n",
                                    f"other stderr noise\n{left_msg}\n")
        if argv[2] != "postgres" else ready_left_dir(argv, **kwargs))
    said_left: list[str] = []
    problems = release_smoke.for_tenant(status, "cerulean", head, runner=ready_left_run, say=said_left.append)
    check(problems == [] and f"switchyard: {left_msg}" in said_left
          and not any("other stderr noise" in line for line in said_left),
          f"run_as relays the could-not-remove stderr line while keeping READY: problems={problems} said={said_left}")

    not_ready_left_dir = Runuser(json.dumps(workflow()))
    not_ready_left_run = lambda argv, **kwargs: (  # noqa
        subprocess.CompletedProcess(argv, 1, "release smoke: NOT READY\nboom\n", f"{left_msg}\n")
        if argv[2] != "postgres" else not_ready_left_dir(argv, **kwargs))
    said_fail: list[str] = []
    problems = release_smoke.for_tenant(status, "cerulean", head, runner=not_ready_left_run, say=said_fail.append)
    check(problems == ["boom"] and f"switchyard: {left_msg}" in said_fail,
          f"run_as relays the could-not-remove stderr line while keeping NOT READY: problems={problems} said={said_fail}")

    from scripts.ticket_board import privileged_operations

    saved = privileged_operations.trusted_release_root
    try:
        privileged_operations.trusted_release_root = lambda commit: str(tmp / "broken")
        said = []
        why = release_smoke.preview(status, "cerulean", runner=Runuser(json.dumps(workflow())), say=said.append)
        check(why.startswith(f"the release smoke found {'e' * 40} NOT READY") and "'scripts' does not import" in why
              and any("NOT READY" in line for line in said),
              f"preview-upgrade's smoke makes a broken release the dry run's reason it is not ready: {why}")
        privileged_operations.trusted_release_root = lambda commit: str(head)
        said = []
        check(release_smoke.preview(status, "audit854", runner=Runuser(""), say=said.append) == ""
              and any(line.endswith("is READY") for line in said)
              and any("the tenant declares no workflow" in line for line in said),
              f"and a healthy one READY, on the example workflow, for a tenant named anything that declares none "
              f"(Audit: the example was refused under any name but its own): {said}")
        never = lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("ran for a tenant already on the release"))
        check(release_smoke.preview(SimpleNamespace(unchanged=True, target_sha="e" * 40), "cerulean", runner=never,
                                    say=said.append) == "",
              "a tenant already on the release has nothing to switch to and is not smoked")
    finally:
        privileged_operations.trusted_release_root = saved


def tenant(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def test_live_stages(tmp: Path, head: Path) -> None:
    sapi = tenant("sapi")
    document = tmp / "sapi.json"
    document.write_text(json.dumps(sapi["document"]))
    base = archive(BASE, tmp / "base")
    done = subprocess.run([sys.executable, "-I", "-B", str(base / "scripts/release_smoke.py"), "--release", str(base),
                           "--project", "sapi", "--workflow", str(document)], capture_output=True, text=True,
                          timeout=release_smoke.STEP_SECONDS * 4)
    check(done.returncode == 1 and "release smoke: NOT READY" in done.stdout
          and "configure_workflow's dry run of the declared workflow failed (HTTP 400)" in done.stdout
          and "configuration omits an existing stage" in done.stdout and "inspection" not in sapi["live_stages"],
          f"79280dab's own smoke refuses sapi's declared workflow, which has no inspection: {done.stdout[-1500:]}")

    for name in ("sapi", "mefp", "syrd"):
        fixture, said = tenant(name), []
        problems = release_smoke.smoke(head, project=name, document=fixture["document"],
                                       live_stages=fixture["live_stages"], say=said.append)
        check(not problems and "release smoke: configure_workflow dry-runs the declared workflow" in said
              and any("its Publisher recorded" in line for line in said),
              f"{name}'s declared workflow, on its live board's stages, is READY: {problems[-2:]} {said}")
        gone = [stage for stage in ("inspection",) if stage not in fixture["live_stages"]]
        check(not gone or f"release smoke: the tenant's live board has no {gone[0]}; each trial removes it from the "
              "throwaway board" in said, f"and {name}'s says which default stages its trials remove: {said}")
    done = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "scripts/release_smoke.py"), "--release", str(head),
                           "--project", "sapi", "--workflow", str(document)], capture_output=True, text=True,
                          timeout=release_smoke.STEP_SECONDS * 4)
    check(done.returncode == 0 and "release smoke: READY" in done.stdout.splitlines(),
          f"by hand, with no --stages, the live stages are the declared workflow's own: {done.stdout[-1500:]}")

    for extra in ("inspection", "uat_delivery"):  # seeded on the throwaway board too; one it never had
        problems = release_smoke.smoke(head, project="sapi", document=sapi["document"],
                                       live_stages=sapi["live_stages"] + [extra], say=[].append)
        joined = "\n".join(problems)
        check("configuration omits an existing stage; preserve it or explicitly request removal" in joined
              and (extra == "inspection" or f"the declared workflow omits the live board's stage {extra}, which its "
                                             "board refuses" in joined)
              and "the declared workflow with the plan gate" in joined,
              f"a workflow that omits the live board's stage {extra} is still refused, every trial of it: {joined}")

    said = []
    runner = Runuser(json.dumps(sapi["document"]), sapi["live_stages"])
    problems = release_smoke.run_as(head, project="sapi", owner=getpass.getuser(), database="sapi_ticket_board",
                                    python=sys.executable, runner=runner, say=said.append)
    stage_read, owner_run = runner.calls[1], runner.calls[-1]
    check(not problems and stage_read[:6] == ["runuser", "-u", "postgres", "--", "env", "-i"]
          and stage_read[-1] == "SELECT name FROM ticket_board.workflow_stages ORDER BY rank"
          and "sapi_ticket_board" in stage_read and "--stages" in owner_run,
          f"root reads the live board's stages as postgres and hands them to the smoke: {problems} {runner.calls}")
    runner = Runuser(json.dumps(sapi["document"]), sapi["live_stages"] + ["uat_delivery"])
    problems = release_smoke.run_as(head, project="sapi", owner=getpass.getuser(), database="sapi_ticket_board",
                                    python=sys.executable, runner=runner, say=said.append)
    check(problems and "omits the live board's stage uat_delivery" in problems[0],
          f"and the smoke judges the workflow by them: {problems}")

    # SYRD-867: an explicit removal is how an operator removes a stage; it is no omission.
    from scripts.ticket_board.documentation_gate import without_documentation_gate

    removing = without_documentation_gate(sapi["document"])
    check("documentation" in sapi["live_stages"] and "documentation" in removing["remove_stages"]
          and "documentation" not in [stage["name"] for stage in removing["stages"]], "sapi's, removing its gate")
    said = []
    problems = release_smoke.smoke(head, project="sapi", document=removing, live_stages=sapi["live_stages"],
                                   say=said.append)
    check(not problems and "release smoke: configure_workflow dry-runs the declared workflow" in said,
          f"a workflow that removes a live stage explicitly is not refused for omitting it: {problems[-2:]}")

    # SYRD-867: judged against no live stages, nothing is ever omitted; a board always has stages, so refuse.
    runner = Runuser(json.dumps(sapi["document"]), [])
    problems = release_smoke.run_as(head, project="sapi", owner=getpass.getuser(), database="sapi_ticket_board",
                                    python=sys.executable, runner=runner, say=said.append)
    check(problems == ["read no live stages from sapi_ticket_board: a board always has stages, so the read is wrong"]
          and len(runner.calls) == 2, f"root's read of no live stages is NOT READY, before any smoke: {problems} "
                                      f"{runner.calls[2:]}")
    empty = tmp / "stages.json"
    empty.write_text("[]")
    done = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "scripts/release_smoke.py"), "--release", str(head),
                           "--project", "sapi", "--workflow", str(document), "--stages", str(empty)],
                          capture_output=True, text=True, timeout=release_smoke.STEP_SECONDS * 4)
    check(done.returncode == 1 and done.stdout.splitlines()[:2] == [
              "release smoke: NOT READY",
              f"read no live stages from {empty}: a board always has stages, so the file is wrong"],
          f"and so is --stages []: {done.stdout[-800:]}")


def test_preview_hook() -> None:
    import upgrade_phases_boundary_test as boundary
    from scripts import release_smoke as module

    reason = "the release smoke found v348 NOT READY: ticket_board/x.py:1 imports scripts.y"
    saved = module.preview
    try:
        for label, finish, dry, answer, asked, code in (
                ("NOT READY", boundary.Finish(), True, reason, True, 1),
                ("READY", boundary.Finish(), True, "", True, 0),
                ("applying", boundary.Finish(), False, reason, False, 0),
                ("not root", boundary.Finish(euid=1006), True, reason, False, 0),
                ("already blocked", boundary.Finish(blocked="syrd348 blocked"), True, reason, False, 1)):
            seen: list = []
            module.preview = lambda status, project, **_kw: seen.append((status, project)) or answer
            result, said, _, _ = boundary.u6(finish, dry_run=dry)
            check(result == code and (seen == [(finish.status, boundary.PROJECT)]) == asked
                  and (any(reason in line for line in said) == (asked and bool(answer))),
                  f"preview-upgrade's release smoke, {label}: asked {asked}, exit {code}: {result} {seen} {said}")
    finally:
        module.preview = saved


def test_watch(tmp: Path) -> None:
    config = SimpleNamespace(project="cerulean")
    from scripts import board_services

    def runner_for(samples):
        answers = iter(samples)

        last = [samples[-1]]

        def run(config, action, unit, **_kwargs):
            assert action.startswith("show --property=") and unit == "cerulean-ticket-board-notify-listener.service"
            answer = next(answers, last[0])  # then it stays as it last was
            if isinstance(answer, tuple):  # (exit, stderr): the owner's manager did not answer
                return subprocess.CompletedProcess([], answer[0], "", answer[1])
            return subprocess.CompletedProcess([], 0, answer, "")
        return run

    steady = "ActiveState=active\nSubState=running\nNRestarts=4\nMainPID=900\n"
    #: SYRD-981: ocstab's deploy reverted on one failed query of a listener that had started.
    busy = (1, "Failed to connect to bus: Connection refused\n")
    log = tmp / "listener.log"
    saved = board_services._run_owner_user_systemctl
    try:
        for label, samples, written, held in (
                ("up, LISTEN logged", [steady] * 40, "old line\nINFO LISTEN ticket_board_state_transition established\n",
                 True),
                ("up, no LISTEN since the start", [steady] * 40, "INFO pane-state authority\n", False),
                ("restarting", [steady, steady, "ActiveState=activating\nSubState=auto-restart\nNRestarts=5\nMainPID=0\n"],
                 "INFO LISTEN ticket_board_state_transition established\n", False),
                ("restarted between two reads, active again", [steady, steady,
                                                              "ActiveState=active\nSubState=running\nNRestarts=5\nMainPID=901\n"],
                 "INFO LISTEN ticket_board_state_transition established\n", False),
                ("one failed status query among good ones", [steady, busy, steady],
                 "INFO LISTEN ticket_board_state_transition established\n", True),
                ("the first status query failed", [busy, steady],
                 "INFO LISTEN ticket_board_state_transition established\n", True),
                ("a failed query hides no restart", [steady, busy,
                                                    "ActiveState=active\nSubState=running\nNRestarts=5\nMainPID=901\n"],
                 "INFO LISTEN ticket_board_state_transition established\n", False),
                ("the manager fails throughout", [busy], "INFO LISTEN ticket_board_state_transition established\n",
                 False)):
            log.write_text("INFO LISTEN ticket_board_state_transition established (before the start)\n")
            start = log.stat().st_size
            with log.open("a") as handle:
                handle.write(written)
            board_services._run_owner_user_systemctl = runner_for(samples)
            now = [0.0]
            said = tenant_release_deploy.listener_holds(
                config, runner=None, config_path=None, log=log, log_from=start, clock=lambda: now[0],
                sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
            check((said == "") == held, f"the watch: {label} -> {'holds' if held else 'does not hold'}: {said!r}")
            if label == "the manager fails throughout":
                check(said.startswith("the owner's manager did not say how cerulean-ticket-board-notify-listener.service "
                                      "is (exit 1): Failed to connect to bus: Connection refused"),
                      f"and says what the manager said: {said!r}")
    finally:
        board_services._run_owner_user_systemctl = saved


def test_syntax_errors(tmp: Path, head: Path) -> None:
    """SYRD-1202: unparseable or non-UTF-8 served files give one plain NOT READY refusal naming that file."""
    for label, rel, content, expected, phrase in (
        ("page", "scripts/ticket_board/frontend_script_app.py",
         b"# line\n# line\ndef broken(:\n", "ticket_board/frontend_script_app.py:3", "has a syntax error"),
        ("other", "scripts/ticket_board/publisher_stage.py",
         b"# line\ndef broken(:\n", "ticket_board/publisher_stage.py:2", "has a syntax error"),
        ("program", "scripts/ticket-board.py",
         b"# line\n# line\n# line\ndef broken(:\n", "scripts/ticket-board.py:4", "has a syntax error"),
        ("null-byte", "scripts/ticket_board/publisher_stage.py",
         b"x = 1\n\x00\n", "ticket_board/publisher_stage.py", "has a syntax error"),
        ("non-utf8", "scripts/ticket_board/publisher_stage.py",
         b'# line\nx = "\xff"\n', "ticket_board/publisher_stage.py:2", "is not valid UTF-8"),
    ):
        broken = tmp / f"syntax-{label}"
        shutil.copytree(head, broken)
        (broken / rel).write_bytes(content)
        done = subprocess.run(
            [sys.executable, "-I", "-B", str(ROOT / "scripts" / "release_smoke.py"),
             "--release", str(broken), "--project", "cerulean"],
            capture_output=True, text=True, timeout=60,
        )
        combined = done.stdout + done.stderr
        check(
            done.returncode == 1
            and done.stdout.splitlines()[:1] == ["release smoke: NOT READY"]
            and expected in done.stdout
            and phrase in done.stdout
            and "Traceback" not in combined
            and "<unknown>" not in combined
            and "None" not in done.stdout,
            f"a broken {label} file {rel} is one plain NOT READY naming {expected}: "
            f"rc={done.returncode} stdout={done.stdout!r} stderr={done.stderr!r}",
        )


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd854-") as name:
        tmp = Path(name)
        head = test_releases(tmp)
        test_syntax_errors(tmp, head)
        test_root_entries(tmp, head)
        test_live_stages(tmp, head)
        test_killed(head)
        test_killed_between_fork_and_exec(tmp)
        test_killed_during_cleanup(tmp, head)
        test_strays(tmp)
        test_stopped_while_a_child_is_made(tmp, head)
        test_cleanup_waits_for_slow_child(tmp, head)
        test_preview_hook()
        test_watch(tmp)
    print(f"release_smoke_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
