#!/usr/bin/env python3
"""A cold sweep: each named suite (or `--all`) run where it can work, from nothing of the invoking pane (SYRD-815).

    python3 tests/sweep.py [--root TREE] [--out DIR] [--jobs N] [--timeout SECONDS] [--no-sandbox]
                           [--against COMMIT] [--no-base-cache] [--record] (--all | SUITE...)
    python3 tests/sweep.py --affected --against COMMIT [--list] [--wide]    # the suites that name what changed
    python3 tests/sweep.py --since COMMIT                          # everything, and who broke what since COMMIT

A SUITE is `tests/<name>.py`, `<name>.py`, `<name>.sh` or `<name>`. `--all` runs every `tests/*_test.py` and
`tests/*_test.sh` in one pool, excluding only suites declared explicit-only in `tests/sweep_requirements.py` (each
printed in the summary). Each suite runs:
- **in a bwrap sandbox** by default: the tree and a disposable HOME writable, everything else read-only, a private
  /tmp and /run, no network, a new pid namespace and session, `env -i` with only HOME, the XDG directories, PATH,
  LANG and PYTHONDONTWRITEBYTECODE=1;
- **on the host** when `tests/sweep_requirements.py` says the sandbox cannot give it what it needs, when bwrap is
  absent, or with --no-sandbox: still `env -i`, a temporary directory other accounts can traverse (a suite that
  drops to another uid must reach its own files), and a disposable HOME -- or none for a suite that calls
  `live_boundary.isolate()` first (read from its syntax), which then builds its own disposable root, as it does
  for a run from a pane.

A suite declared load-sensitive that fails is run once more, alone, and reported as passing on retry if it does.
Each suite's output goes to DIR/<name>.log; one line per suite is printed, then a summary. A suite that is not green
says how it ended on its printed line, in its log's last line and in report.json (`ended`): its exit code, or the
signal that killed it by name, and when it started and ended (SYRD-1313). Without `--against`, the exit status is 1
when any suite failed. Suites start longest first, by the times earlier sweeps recorded (SYRD-1112).

**One large sweep at a time on the host** (SYRD-1112): a run of TURN_SUITES suites or more takes the host's turn
(`/tmp/switchyard-sweep.turn`, a lock the kernel drops when its holder dies) and, without `--jobs`, three quarters of
the cores. A second one waits, says whom for, and keeps its wait off its own lease. Smaller runs do not wait.

With `--against COMMIT` (SYRD-1041), only red suites are rerun on a clean temporary checkout of COMMIT (placed beside
`--root` when writable so `/tmp`-isolated suites still see the checkout, and always removed when done, including on
interrupt). They run side by side with the rest of the first pass, as soon as each turns red. When both trees fail with
different final output lines (after stripping paths, hashes and numbers), the suite is rerun alone on the base and on
the candidate; if the failure still differs it is reported as **broken here** with both lines printed rather than hidden
as **also red there**. No suite is called broken or new here before it has also failed alone. A result saved for an
earlier commit of the base is reused only when everything changed since is under `tests/` or `docs/` and the suite was
watched to read none of it. Each red suite is reported as one of:
- **broken here**: passes there, fails here twice (or fails here twice with a different failure than on the base);
- **also red there**;
- **new here**: the suite does not exist there;
- **passed on rerun**.
A red suite whose declared requirement in `tests/sweep_requirements.py` (`REQUIRES`) is missing according to a
once-per-run probe is reported in its own **could not run here** list with that requirement, never as **also red
there**, and does not change the exit status (SYRD-1064). A suite missing what only a pane gives (`sweep_needs`) is
listed there without being run or counted red, and the sweep ends with the command for a pane (SYRD-1207). The exit
status is non-zero only when something is broken here, or a new suite is red. It never runs as root: guard-only suites
(SYRD-808) are not for a sweep that does.

`--affected` picks the suites that are changed, name a changed file or guard the checkout, and says why; those that
only open one are left to the next batch unless `--wide` (`sweep_pick`). `--since COMMIT` sweeps everything, keeps
what each passing suite opened for `--affected` to pick by (`--record` does so for any other run of a committed tree),
and names the commit that broke each broken suite (`sweep_trace`, SYRD-1119).

A sweep that is killed cannot remove the `/tmp/sweep.*` folders and base checkouts it made. The next sweep does, unless a
process still uses them (`sweep_scratch`, SYRD-1153).

The sweep tells the board how long its own guards let it run (SYRD-882): ceil(suites / jobs) x timeout, twice for a
retry, plus one more timeout, declared for its session as `switchyard-bounded --expect` declares one, and withdrawn
when it ends. So the Director hears only of a sweep that outlives its own guard -- a hang -- not of every long healthy
one. A declaration already standing for the session (an outer `switchyard-bounded`) is left as it is.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Iterator
import contextlib
from dataclasses import dataclass
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import live_boundary  # noqa: E402
import sweep_requirements  # noqa: E402

ROOT = HERE.parent
sys.path.insert(1, str(ROOT))
from scripts.ticket_board import execution_lease  # noqa: E402
from sweep_failures import (  # noqa: E402
    _failure_line, _is_drift_only, _normalize_failure_line, _normalized_failure, _same_failure, folders_header,
)
import sweep_coverage  # noqa: E402
import sweep_failures  # noqa: E402
import sweep_needs  # noqa: E402
import sweep_pick  # noqa: E402
import sweep_queue  # noqa: E402
import sweep_scratch  # noqa: E402
import sweep_trace  # noqa: E402
from sweep_scratch import git_common_dir as _git_common_dir  # noqa: E402
from sweep_queue import (  # noqa: E402
    TURN_LEASE_SECONDS, TURN_SUITES, Scheduler, choose_jobs, choose_turn_jobs, host_turn, load_times, save_times,
    turn_suites, write_atomically,
)
from sweep_reads import ReadWatch, unread_change  # noqa: E402

#: The tool's own files: a base result saved by another version of any of them is not trusted.
TOOL_FILES = ("sweep.py", "sweep_coverage.py", "sweep_failures.py", "sweep_needs.py", "sweep_pick.py",
              "sweep_queue.py", "sweep_reads.py", "sweep_scratch.py", "sweep_trace.py")

PATH = "/usr/local/bin:/usr/bin:/bin"
LIVE_PANE_STORES = ("TICKET_BOARD_PANE_SESSION_DIR", "TICKET_BOARD_PANE_STATE_DIR")
VERDICTS = ("broken here", "new here", "also red there", "passed on rerun")
BASE_CACHE_SCHEMA = 2
MAX_CACHED_BASES = 8
UNTIMED_SECONDS = 60.0  # what a suite with no recorded time is ordered as
_alone = threading.Lock()  # a retry runs with nothing else running
_procs_lock = threading.RLock()
_active_procs: set[subprocess.Popen] = set()
_active_groups: set[subprocess.Popen] = set()  # those of them that lead a process group of their own
_cancel = threading.Event()


class _Interrupted(BaseException):
    def __init__(self, signum: int) -> None:
        super().__init__(f"interrupted by signal {signum}")
        self.signum = signum


@dataclass
class Plan:
    suite: str  # tests/<name>.py or tests/<name>.sh
    where: str  # "sandbox" or "host"
    why: str  # why the host, or ""


@dataclass
class Result:
    plan: Plan
    status: str  # PASS, FAIL, PASS-ON-RETRY, TIMEOUT, INTERRUPTED
    seconds: float
    log: Path
    ending: str = ""  # how the suite's process ended, in words (SYRD-1313)


def _requirements_for(root: Path) -> types.ModuleType:
    """Load `tests/sweep_requirements.py` from `root` when sweeping another checkout, else use this tree's module."""
    resolved = root.resolve()
    candidate = resolved / "tests" / "sweep_requirements.py"
    if resolved == ROOT.resolve() or not candidate.is_file():
        return sweep_requirements
    spec = importlib.util.spec_from_file_location(f"_sweep_requirements_{abs(hash(str(candidate)))}", candidate)
    if spec is None or spec.loader is None:
        return sweep_requirements
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _host_reason(reqs: types.ModuleType, suite: str) -> str:
    return reqs.host_reason(suite)


def _load_sensitive(reqs: types.ModuleType, suite: str) -> bool:
    return bool(reqs.load_sensitive(suite))


def _isolates_in_main(reqs: types.ModuleType, suite: str) -> bool:
    return bool(reqs.isolates_in_main(suite))


def _explicit_only_reason(reqs: types.ModuleType, suite: str) -> str:
    if hasattr(reqs, "explicit_only_reason"):
        return str(reqs.explicit_only_reason(suite))
    return sweep_requirements.explicit_only_reason(suite)


def _suite_requirements(reqs: types.ModuleType, suite: str) -> tuple[str, ...]:
    if hasattr(reqs, "requirements"):
        return tuple(reqs.requirements(suite))
    return ()


def _stop_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    except OSError:
        pass


def _probe_second_uid_userns() -> bool:
    unshare = shutil.which("unshare")
    if not unshare:
        return False
    with _procs_lock:
        if _cancel.is_set():
            raise _Interrupted(signal.SIGTERM)
        try:
            proc = subprocess.Popen(
                [unshare, "--user", "--map-auto", "true"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError:
            return False
        _active_procs.add(proc)
    try:
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            _stop_proc(proc)
            return False
        except BaseException:
            _stop_proc(proc)
            raise
        return proc.returncode == 0
    finally:
        with _procs_lock:
            _active_procs.discard(proc)


def _probe_root() -> bool:
    return os.geteuid() == 0


def _probe_claude_sdk() -> bool:
    return os.access("/opt/switchyard/claude-sdk-venv/bin/python3", os.X_OK)


REQUIREMENT_PROBES: dict[str, Callable[[], bool]] = {
    **sweep_needs.PROBES,
    "a second uid in a user namespace": _probe_second_uid_userns,
    "root": _probe_root,
    "the claude-sdk package": _probe_claude_sdk,
    "the claude CLI": lambda: os.access(os.environ.get("SWITCHYARD_CLAUDE_CLI") or "/opt/claude-code/bin/claude", os.X_OK),
}


def probe_requirements(needed: Iterable[str]) -> dict[str, bool]:
    """Probe each declared requirement at most once per sweep; unknown names default to True (never hide a failure)."""
    probed: dict[str, bool] = {}
    for req in sorted(set(needed)):
        probe = REQUIREMENT_PROBES.get(req)
        probed[req] = True if probe is None else bool(probe())
    return probed


def _missing_requirement(reqs: types.ModuleType, suite: str, available: dict[str, bool]) -> str:
    for req in _suite_requirements(reqs, suite):
        if not available.get(req, True):
            return req
    return ""


def normalise(suite: str, *, root: Path | None = None) -> str:
    name = suite.rsplit("/", 1)[-1]
    if not name.endswith((".py", ".sh")):
        if root is not None and not (root / "tests" / f"{name}.py").is_file() and (root / "tests" / f"{name}.sh").is_file():
            name += ".sh"
        else:
            name += ".py"
    return f"tests/{name}"


def discover_all(root: Path, *, reqs: types.ModuleType | None = None) -> tuple[list[str], list[tuple[str, str]]]:
    """Every `tests/*_test.py` and `tests/*_test.sh` under `root`, split into runnable suites and declared exclusions."""
    active_reqs = sweep_requirements if reqs is None else reqs
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return [], []
    selected: list[str] = []
    excluded: list[tuple[str, str]] = []
    for path in sorted(tests_dir.iterdir(), key=lambda p: p.name):
        if not path.is_file() or not path.name.endswith(("_test.py", "_test.sh")):
            continue
        reason = _explicit_only_reason(active_reqs, path.name)
        if reason:
            excluded.append((path.stem, reason))
        else:
            selected.append(f"tests/{path.name}")
    return selected, excluded


def plan(suite: str, *, sandbox: bool = True, bwrap: str | None = None,
         reqs: types.ModuleType | None = None, root: Path | None = None) -> Plan:
    path = normalise(suite, root=root)
    reason = _host_reason(sweep_requirements if reqs is None else reqs, path)
    if reason:
        return Plan(path, "host", f"needs {reason}")
    if not sandbox:
        return Plan(path, "host", "--no-sandbox")
    if not (bwrap if bwrap is not None else shutil.which("bwrap")):
        return Plan(path, "host", "bwrap is not installed")
    return Plan(path, "sandbox", "")


def _scratch() -> Path:
    """A fresh directory under the system temporary directory, traversable by other accounts, its own subdirs ours."""
    root = sweep_scratch.make(sweep_scratch.SUITE, Path("/tmp"))
    root.chmod(0o711)
    for name in ("home", "config", "state", "run", "tmp"):
        (root / name).mkdir(mode=0o700)
    (root / "tmp").chmod(0o1777)  # a TMPDIR the suite's namespace uids can create their own entries in
    return root


def base_env(scratch: Path) -> dict[str, str]:
    return {"PATH": PATH, "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", "HOME": str(scratch / "home"),
            "XDG_CONFIG_HOME": str(scratch / "config"), "XDG_STATE_HOME": str(scratch / "state"),
            "XDG_RUNTIME_DIR": str(scratch / "run"), "TMPDIR": str(scratch / "tmp")}


def host_env(plan_: Plan, scratch: Path, root: Path, *, reqs: types.ModuleType | None = None) -> dict[str, str]:
    env = base_env(scratch)
    source = root / plan_.suite
    active_reqs = sweep_requirements if reqs is None else reqs
    # Read from its syntax: a module-level isolate() before any production import, or a suite declared to call it
    # first in main(). One that only mentions it, or calls it later, would hold the live store names (SYRD-820).
    text = source.read_text(encoding="utf-8", errors="replace") if source.suffix == ".py" else ""
    if text and (live_boundary.isolates_first(text) or _isolates_in_main(active_reqs, plan_.suite)):
        # Its own disposable root, as for a run from a pane; a fixture HOME would read as "prepared on purpose"
        # and leave its namespace children without one (SYRD-806 triage).
        env["HOME"] = ""
        for name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"):
            env.pop(name)
        # And which stores the live pane this sweep runs from writes in: isolate() reads these before it removes
        # them, so its sentinel lets that pane's own hooks keep rewriting their records (and nothing else) while
        # the suite runs. Without them every such rewrite is drift (SYRD-815).
        for name in LIVE_PANE_STORES:
            if os.environ.get(name):
                env[name] = os.environ[name]
    return env


def command(plan_: Plan) -> list[str]:
    return ["bash", plan_.suite] if plan_.suite.endswith(".sh") else [sys.executable, "-B", plan_.suite]


def sandbox_argv(plan_: Plan, scratch: Path, root: Path, *, bwrap: str = "bwrap",
                 cov: sweep_coverage.CoverageSession | None = None) -> list[str]:
    env = base_env(scratch)
    extra_ro: list[str] = []
    if cov is not None:
        extra_ro.extend(cov.bwrap_binds())
        cov.patch_sandbox_env(env)
    common = _git_common_dir(root)
    if common is not None:
        resolved_root = root.resolve()
        if not common.is_relative_to(resolved_root) and (
                common.is_relative_to(Path("/tmp")) or common.is_relative_to(Path("/run"))):
            # When the repository itself lives under /tmp or /run (e.g. a temporary clone), --tmpfs hides the
            # shared .git directory that a linked worktree points to; expose it read-only just as --ro-bind / /
            # already does for repositories outside /tmp.
            extra_ro.extend(["--ro-bind", str(common), str(common)])
    return [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/run", "--tmpfs", "/tmp",
            *extra_ro, "--bind", str(root), str(root), "--bind", str(scratch), str(scratch),
            "--unshare-net", "--unshare-pid", "--die-with-parent", "--new-session", "--chdir", str(root),
            "env", "-i", *[f"{key}={value}" for key, value in env.items()], *command(plan_)]


def _drain_active(grace: float = 2.0) -> None:
    with _procs_lock:
        _cancel.set()
        procs = list(_active_procs)
        groups = list(_active_groups)
    # A checkout being made on a worker thread is not interrupted there: its whole group is stopped from here.
    for proc in groups:
        _stop_process_group(proc.pid, grace=grace, proc=proc)
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
    deadline = time.monotonic() + grace
    for proc in procs:
        remaining = max(0.0, deadline - time.monotonic())
        if proc.poll() is None:
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass


def _reset_suite_signals() -> None:
    """A sweep started with `&` in a script inherits SIG_IGN for SIGINT and SIGQUIT; a suite gets SIG_DFL (SYRD-1251)."""
    for sig in (signal.SIGINT, signal.SIGQUIT):
        signal.signal(sig, signal.SIG_DFL)


def run_once(plan_: Plan, *, root: Path, log: Path, timeout: float,
             reqs: types.ModuleType | None = None, watch: "ReadWatch | None" = None,
             record_functions: dict[str, object] | None = None) -> tuple[str, str]:
    """Run the suite once into `log`: its status, and how its process ended (SYRD-1313), which the log's last line says."""
    if _cancel.is_set():
        return "INTERRUPTED", "the sweep was interrupted before the suite started"
    scratch = _scratch()
    cov = sweep_coverage.CoverageSession(scratch, root) if record_functions is not None else None
    clock = time.monotonic()
    ending, logged = "the sweep stopped before the suite ended", False
    try:
        if plan_.where == "sandbox":
            argv, env = sandbox_argv(plan_, scratch, root, cov=cov), {"PATH": PATH}
        else:
            argv, env = command(plan_), host_env(plan_, scratch, root, reqs=reqs)
            if cov is not None:
                cov.patch_host_env(env)
        with log.open("w", encoding="utf-8") as head:
            head.write(f"# {plan_.suite}: {plan_.where}{' (' + plan_.why + ')' if plan_.why else ''}\n")
            head.write(folders_header(plan_.suite, scratch, root))
            head.write(f"# {plan_.suite}: started {sweep_failures.now()}\n")
        logged = True
        # Appended, not written over: a process the suite leaves behind writes after the ending, not over it (SYRD-1313).
        with log.open("a", encoding="utf-8") as out:
            if watch is not None:
                watch.start()  # here, so that nothing the sweep itself reads of the checkout counts
            with _procs_lock:
                if _cancel.is_set():
                    ending = "the sweep was interrupted before the suite started"
                    return "INTERRUPTED", ending
                proc = subprocess.Popen(argv, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                        stderr=subprocess.STDOUT, preexec_fn=_reset_suite_signals)
                _active_procs.add(proc)
            try:
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    stopped = sweep_failures.stop_after_timeout(proc)
                    ending = f"timed out after {timeout:g}s: stopped with {stopped}"
                    return "TIMEOUT", ending
            finally:
                with _procs_lock:
                    _active_procs.discard(proc)
        ending = sweep_failures.describe_exit(proc.returncode)
        if _cancel.is_set():
            return "INTERRUPTED", ending + "; the sweep was interrupted"
        if cov is not None and proc.returncode == 0:
            record_functions.clear()
            record_functions.update(cov.collect())
        return ("PASS" if proc.returncode == 0 else "FAIL"), ending
    finally:
        sweep_scratch.discard(scratch)
        if logged:
            sweep_failures.end_log(log, plan_.suite, clock, ending)


def run_suite(plan_: Plan, *, root: Path, out: Path, timeout: float,
              reqs: types.ModuleType | None = None, allow_retry: bool = True,
              watch: "ReadWatch | None" = None,
              record_functions: dict[str, object] | None = None) -> Result:
    started = time.monotonic()
    active_reqs = sweep_requirements if reqs is None else reqs
    log = out / f"{Path(plan_.suite).stem}.log"
    status, ending = run_once(plan_, root=root, log=log, timeout=timeout, reqs=active_reqs, watch=watch,
                              record_functions=record_functions)
    if allow_retry and status in ("FAIL", "TIMEOUT") and not _cancel.is_set() and _load_sensitive(active_reqs, plan_.suite):
        with _alone:
            if not _cancel.is_set():
                first = log.read_text(encoding="utf-8", errors="replace")
                retry = log.with_suffix(".retry.log")
                retry_status, _retry_ending = run_once(plan_, root=root, log=retry, timeout=timeout, reqs=active_reqs,
                                                       watch=watch, record_functions=record_functions)
                if retry_status == "PASS":
                    status = "PASS-ON-RETRY"
                    log.write_text(first + "\n# retried alone (load-sensitive): passed; see the .retry.log\n")
                elif retry_status == "INTERRUPTED":
                    status = "INTERRUPTED"
    return Result(plan_, status, time.monotonic() - started, log, ending)


def default_times_path() -> Path:
    """Where each suite's last time is kept, for starting the longest first."""
    return default_base_cache_dir().parent / "sweep-times.json"


def _git_stdout(root: Path, *args: str) -> str | None:
    done = subprocess.run(["git", "-C", str(root), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else None


def _git_info(root: Path) -> tuple[str | None, str | None, bool]:
    commit = _git_stdout(root, "rev-parse", "--verify", "HEAD^{commit}")
    tree = _git_stdout(root, "rev-parse", "--verify", "HEAD^{tree}") if commit else None
    dirty = False
    if commit:
        status = _git_stdout(root, "status", "--porcelain")
        dirty = bool(status)
    return commit, tree, dirty


def _resolve_commit(root: Path, ref: str) -> str:
    done = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", f"{ref}^{{commit}}"],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip()
        raise SystemExit(f"sweep: cannot resolve --against {ref!r} in {root}: {detail}")
    return done.stdout.strip()


def _stop_process_group(pgid: int, grace: float = 2.0, proc: subprocess.Popen | None = None) -> None:
    """Terminate a process group and wait until every member (e.g. git reset --hard) has exited."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if proc is not None:
            proc.poll()
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        except OSError:
            return
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        return
    kill_deadline = time.monotonic() + 5.0
    while time.monotonic() < kill_deadline:
        if proc is not None:
            proc.poll()
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        except OSError:
            return
        time.sleep(0.05)


@contextlib.contextmanager
def _clean_checkout(root: Path, commit: str) -> Iterator[Path]:
    """A detached git worktree of `commit` placed beside `root` when writable (else /tmp), always removed on exit."""
    parent = sweep_scratch.make(sweep_scratch.CHECKOUT, sweep_scratch.checkout_base(root))
    parent.chmod(0o755)
    checkout = parent / "tree"
    try:
        with _procs_lock:
            if _cancel.is_set():
                raise _Interrupted(signal.SIGTERM)
            proc = subprocess.Popen(
                ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", "worktree", "add", "--detach", "--quiet",
                 str(checkout), commit],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                start_new_session=True,
            )
            _active_procs.add(proc)
            _active_groups.add(proc)
        try:
            stdout, stderr = proc.communicate()
        except BaseException:
            _stop_process_group(proc.pid, proc=proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            raise
        finally:
            with _procs_lock:
                _active_procs.discard(proc)
                _active_groups.discard(proc)
        if _cancel.is_set():
            raise _Interrupted(signal.SIGTERM)
        if proc.returncode != 0:
            detail = (stderr or stdout).strip()
            raise SystemExit(f"sweep: git worktree add failed for {commit}: {detail}")
        checkout.chmod(0o755)
        yield checkout
    finally:
        sweep_scratch.unregister_checkout(root, parent)
        sweep_scratch.discard(parent)


def default_base_cache_dir() -> Path:
    """Per-account cache directory for saved base-checkout suite results."""
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "switchyard" / "sweep-base-cache"


def _bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha256(path: Path) -> str:
    try:
        return _bytes_sha256(path.read_bytes())
    except OSError:
        return ""


def _sweep_tool_hash() -> str:
    here = Path(__file__).resolve().parent
    return _bytes_sha256("".join(_file_sha256(here / name) for name in TOOL_FILES).encode("ascii"))


def _base_cache_key(*, base_tree: str, suite: str, where: str, sweep_hash: str, reqs_hash: str,
                    timeout: float = 1500.0, python_version: str | None = None,
                    account: str | None = None) -> dict[str, object]:
    return {
        "schema": BASE_CACHE_SCHEMA,
        "base_tree": base_tree,
        "suite": suite,
        "where": where,
        "sweep_hash": sweep_hash,
        "reqs_hash": reqs_hash,
        "timeout": float(timeout),
        "python_version": sys.version if python_version is None else python_version,
        "account": f"{os.geteuid()}:{os.getegid()}" if account is None else account,
    }


def _base_cache_path(cache_dir: Path, base_tree: str, key: dict[str, object]) -> Path:
    # The file's name leaves the tree out, so that the same suite's entry is found under an earlier base.
    rest = {name: value for name, value in key.items() if name != "base_tree"}
    canonical = json.dumps(rest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = _bytes_sha256(canonical)[:24]
    stem = Path(str(key["suite"])).stem
    return cache_dir / base_tree / f"{stem}-{digest}.json"


def _read_base_entry(cache_dir: Path, base_tree: str, key: dict[str, object]) -> dict[str, object] | None:
    path = _base_cache_path(cache_dir, base_tree, key)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("key") != {**key, "base_tree": base_tree}:
        return None
    if data.get("status") not in ("PASS", "PASS-ON-RETRY", "FAIL", "TIMEOUT") or not isinstance(data.get("log"), str):
        return None
    return data


def _entry_result(entry: dict[str, object], plan_: Plan, out_log: Path) -> Result | None:
    try:
        out_log.parent.mkdir(parents=True, exist_ok=True)
        out_log.write_text(str(entry["log"]), encoding="utf-8")
    except OSError:
        return None
    seconds = entry.get("seconds")
    return Result(plan_, str(entry["status"]), float(seconds) if isinstance(seconds, (int, float)) else 0.0, out_log)


def _load_base_cache(cache_dir: Path, base_tree: str, key: dict[str, object], plan_: Plan,
                     out_log: Path) -> Result | None:
    """The saved result of this very base tree, or None."""
    entry = _read_base_entry(cache_dir, base_tree, key)
    if entry is None:
        return None
    with contextlib.suppress(OSError):
        os.utime(_base_cache_path(cache_dir, base_tree, key).parent, None)
    return _entry_result(entry, plan_, out_log)


def _cached_trees(cache_dir: Path) -> list[str]:
    """The base trees with saved results, the most recently used first."""
    try:
        return [p.name for p in sorted((p for p in cache_dir.iterdir() if p.is_dir()),
                                       key=lambda p: p.stat().st_mtime, reverse=True)]
    except OSError:
        return []


def _prior_base(root: Path, cache_dir: Path, base_tree: str, key: dict[str, object]) -> tuple[dict[str, object] | None, str]:
    """The saved entry to go by and the tree it was measured on: this base's own, or an earlier base's when nothing
    the run read has changed since."""
    for tree in [base_tree, *(name for name in _cached_trees(cache_dir) if name != base_tree)]:
        entry = _read_base_entry(cache_dir, tree, key)
        if entry is not None and (tree == base_tree or unread_change(root, tree, base_tree, entry.get("reads"))):
            return entry, tree
    return None, ""


def _save_base_cache(cache_dir: Path, base_tree: str, key: dict[str, object], result: Result, *,
                     reads: object = None) -> None:
    if result.status not in ("PASS", "PASS-ON-RETRY", "FAIL", "TIMEOUT"):
        return
    if _is_drift_only(result):
        return
    try:
        log_text = result.log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    payload = {
        "key": key,
        "status": result.status,
        "seconds": result.seconds,
        "log": log_text,
        "reads": reads,
    }
    target = _base_cache_path(cache_dir, base_tree, key)
    write_atomically(target, json.dumps(payload, sort_keys=True))
    with contextlib.suppress(OSError):
        os.utime(target.parent, None)


def _prune_base_cache(cache_dir: Path, keep_tree: str, *, max_bases: int = MAX_CACHED_BASES) -> None:
    try:
        entries = [p for p in cache_dir.iterdir() if p.is_dir()]
    except OSError:
        return
    def _mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0
    entries.sort(key=_mtime, reverse=True)
    kept = 0
    for entry in entries:
        if entry.name == keep_tree:
            kept += 1
            continue
        if kept < max_bases:
            kept += 1
            continue
        shutil.rmtree(entry, ignore_errors=True)


def _git_show_bytes(root: Path, spec: str) -> bytes | None:
    done = subprocess.run(["git", "-C", str(root), "show", spec], stdin=subprocess.DEVNULL, capture_output=True)
    return done.stdout if done.returncode == 0 else None


def _git_object_exists(root: Path, spec: str) -> bool:
    done = subprocess.run(["git", "-C", str(root), "cat-file", "-e", spec],
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return done.returncode == 0


def _requirements_from_bytes(data: bytes | None, label: str) -> types.ModuleType:
    if data is None:
        return sweep_requirements
    module = types.ModuleType(f"_sweep_requirements_git_{abs(hash(label))}")
    try:
        exec(compile(data.decode("utf-8", errors="replace"), f"{label}:tests/sweep_requirements.py", "exec"),
             module.__dict__)
    except Exception:
        return sweep_requirements
    return module


class _Comparison:
    """Classify every red suite against a clean checkout of `base_commit`, reusing saved base results when safe.

    `red` is told of each red suite as the first pass finds it and puts the runs it needs into the same scheduler, so
    they go on side by side with the rest; `finish`, after the scheduler is done, makes the runs that must be alone."""

    def __init__(self, scheduler: Scheduler, *, root: Path, base_commit: str, out: Path, timeout: float,
                 sandbox: bool, reqs: types.ModuleType, use_base_cache: bool = True,
                 base_cache_dir: Path | None = None) -> None:
        self.scheduler, self.root, self.base_commit, self.out = scheduler, root, base_commit, out
        self.timeout, self.sandbox, self.reqs, self.use_cache = timeout, sandbox, reqs, use_base_cache
        self.cache_dir = default_base_cache_dir() if base_cache_dir is None else base_cache_dir
        self.base_tree = _git_stdout(root, "rev-parse", "--verify", f"{base_commit}^{{tree}}") or ""
        self.sweep_hash = _sweep_tool_hash()
        reqs_bytes = _git_show_bytes(root, f"{base_commit}:tests/sweep_requirements.py")
        self.reqs_hash = _bytes_sha256(reqs_bytes) if reqs_bytes is not None else ""
        self.base_reqs = _requirements_from_bytes(reqs_bytes, base_commit)
        self.verdicts: dict[str, list[str]] = {label: [] for label in VERDICTS}
        self.different_failures: dict[str, tuple[str, str]] = {}
        self.drift_only: list[str] = []
        self.reused_base = 0
        self.reused_earlier = 0
        self._alone_reruns: list[tuple[Result, bool]] = []  # (candidate, new here) still failing side by side
        self._differing: list[tuple[Result, Result, dict[str, object]]] = []  # (candidate, base, cache key)
        self._checkouts = sweep_trace.Checkouts(lambda: _clean_checkout(root, base_commit))

    def close(self) -> None:
        self._checkouts.close()

    def _run_base(self, suite: str, out: Path, *, allow_retry: bool = True) -> tuple[Result, object]:
        with self._checkouts.one() as tree:
            watch = ReadWatch(tree)
            try:
                out.mkdir(parents=True, exist_ok=True)
                plan_ = plan(suite, sandbox=self.sandbox, reqs=self.base_reqs, root=tree)
                result = run_suite(plan_, root=tree, out=out, timeout=self.timeout, reqs=self.base_reqs,
                                   allow_retry=allow_retry, watch=watch)
                return result, watch.reads()
            finally:
                watch.close()

    def _run_candidate(self, result: Result) -> Result:
        rerun_out = self.out / "rerun"
        rerun_out.mkdir(parents=True, exist_ok=True)
        rerun = run_suite(result.plan, root=self.root, out=rerun_out, timeout=self.timeout, reqs=self.reqs,
                          allow_retry=False)
        if rerun.status == "INTERRUPTED":
            raise _Interrupted(signal.SIGTERM)
        return rerun

    def _key(self, plan_: Plan) -> dict[str, object]:
        return _base_cache_key(base_tree=self.base_tree, suite=plan_.suite, where=plan_.where,
                               sweep_hash=self.sweep_hash, reqs_hash=self.reqs_hash, timeout=self.timeout)

    # -- the first pass tells us

    def red(self, result: Result) -> None:
        suite = result.plan.suite
        if _is_drift_only(result):
            self.drift_only.append(Path(suite).stem)
            return
        if not _git_object_exists(self.root, f"{self.base_commit}:{suite}"):
            self._rerun_beside(result, new=True)
            return
        base_plan = plan(suite, sandbox=self.sandbox, reqs=self.base_reqs)
        key = self._key(base_plan)
        prior, prior_tree = (None, "")
        if self.use_cache and self.base_tree:
            prior, prior_tree = _prior_base(self.root, self.cache_dir, self.base_tree, key)
        if prior is not None:
            cached = _entry_result(prior, base_plan, self.out / "against" / f"{Path(suite).stem}.log")
            if (cached is not None
                    and cached.status in ("FAIL", "TIMEOUT")
                    and not _is_drift_only(cached)
                    and not _is_drift_only(result)
                    and _normalized_failure(result) == _normalized_failure(cached)):
                self.reused_base += 1
                if prior_tree != self.base_tree:
                    self.reused_earlier += 1
                    _save_base_cache(self.cache_dir, self.base_tree, key, cached, reads=prior.get("reads"))
                else:
                    with contextlib.suppress(OSError):
                        os.utime(self.cache_dir / self.base_tree, None)
                self.verdicts["also red there"].append(Path(suite).stem)
                return
        self.scheduler.add(result.seconds, lambda: self._run_base(suite, self.out / "against"),
                           lambda done: self._base_done(result, key, done))

    def _base_done(self, result: Result, key: dict[str, object], done: tuple[Result, object]) -> None:
        base, reads = done
        if base.status == "INTERRUPTED":
            raise _Interrupted(signal.SIGTERM)
        key = self._key(base.plan)
        if self._base_passes(base):
            self._save(key, base, reads)
            self._rerun_beside(result, new=False)
            return
        if _is_drift_only(result) or _normalized_failure(result) != _normalized_failure(base):
            self._differing.append((result, base, key))
            return
        if self.use_cache and self._failed_so_before(key, base):
            self._also_red(result, key, base, reads)
            return
        # One failing run of the base may be a flake, and would hide a real break: it runs once more, beside the rest.
        suite = result.plan.suite
        self.scheduler.add(base.seconds, lambda: self._run_base(suite, self.out / "against-confirm"),
                           lambda again: self._confirmed(result, key, base, again))

    def _confirmed(self, result: Result, key: dict[str, object], first: Result, done: tuple[Result, object]) -> None:
        again, reads = done
        if again.status == "INTERRUPTED":
            raise _Interrupted(signal.SIGTERM)
        if self._base_passes(again):
            self._save(key, again, reads)
            self._rerun_beside(result, new=False)
        elif _same_failure(first, again):
            self._also_red(result, key, again, reads)
        else:
            self.verdicts["also red there"].append(Path(result.plan.suite).stem)  # not saved: the runs disagree

    @staticmethod
    def _base_passes(base: Result) -> bool:
        return base.status in ("PASS", "PASS-ON-RETRY") or _is_drift_only(base)

    def _save(self, key: dict[str, object], base: Result, reads: object) -> None:
        if self.base_tree:
            _save_base_cache(self.cache_dir, self.base_tree, key, base, reads=reads)

    def _also_red(self, result: Result, key: dict[str, object], base: Result, reads: object) -> None:
        self.verdicts["also red there"].append(Path(result.plan.suite).stem)
        self._save(key, base, reads)

    def _failed_so_before(self, key: dict[str, object], base: Result) -> bool:
        """Whether a saved run of the base suite, on any base tree, failed as `base` did."""
        log = self.out / "against-prior" / f"{Path(base.plan.suite).stem}.log"
        for tree in _cached_trees(self.cache_dir):
            entry = _read_base_entry(self.cache_dir, tree, {**key, "base_tree": tree})
            earlier = None if entry is None else _entry_result(entry, base.plan, log)
            if earlier is not None and _same_failure(earlier, base):
                return True
        return False

    def _rerun_beside(self, result: Result, *, new: bool) -> None:
        """A red suite that passes on the base (or is not there) runs again here. A pass settles it; a second failure
        under this load does not, and waits to be run alone."""
        if _load_sensitive(self.reqs, result.plan.suite):
            self._alone_reruns.append((result, new))
            return

        def settle(rerun: Result) -> None:
            if not self._passed_or_drifted(result, rerun):
                self._alone_reruns.append((result, new))

        self.scheduler.add(result.seconds, lambda: self._run_candidate(result), settle)

    def _passed_or_drifted(self, result: Result, rerun: Result) -> bool:
        stem = Path(result.plan.suite).stem
        if rerun.status == "PASS":
            self.verdicts["passed on rerun"].append(stem)
        elif _is_drift_only(rerun):
            self.drift_only.append(stem)
        else:
            return False
        return True

    # -- after the scheduler: what needs the machine to itself

    def finish(self) -> None:
        for result, first, key in sorted(self._differing, key=lambda item: Path(item[0].plan.suite).stem):
            if _cancel.is_set():
                raise _Interrupted(signal.SIGTERM)
            stem = Path(result.plan.suite).stem
            base, reads = self._run_base(result.plan.suite, self.out / "against-rerun", allow_retry=False)
            if base.status == "INTERRUPTED":
                raise _Interrupted(signal.SIGTERM)
            base_green = self._base_passes(base)
            if base_green or (not _is_drift_only(first) and _same_failure(first, base)):
                self._save(key, base, reads)
            base_line = _failure_line(base)
            if not base_green and not _is_drift_only(result) \
                    and _normalized_failure(result) == _normalized_failure(base):
                self.verdicts["also red there"].append(stem)
                continue
            rerun = self._run_candidate(result)
            if self._passed_or_drifted(result, rerun):
                continue
            here_line = _failure_line(rerun)
            if base_green:
                self.verdicts["broken here"].append(stem)
            elif _normalized_failure(rerun) == _normalized_failure(base):
                self.verdicts["also red there"].append(stem)
            else:
                self.verdicts["broken here"].append(stem)
                self.different_failures[stem] = (here_line, base_line)
        for result, new in sorted(self._alone_reruns, key=lambda item: Path(item[0].plan.suite).stem):
            if _cancel.is_set():
                raise _Interrupted(signal.SIGTERM)
            if not self._passed_or_drifted(result, self._run_candidate(result)):
                self.verdicts["new here" if new else "broken here"].append(Path(result.plan.suite).stem)
        for names in (*self.verdicts.values(), self.drift_only):
            names.sort()
        if self.base_tree:
            _prune_base_cache(self.cache_dir, self.base_tree)

    # -- since: which commit broke it

    def bad_at(self, commit: str, suite: str) -> bool:
        """Whether `suite`, run alone on `commit`, fails as it does here: for one red on the base too, differently."""
        if not _git_object_exists(self.root, f"{commit}:{suite}"):
            return False
        reqs = _requirements_from_bytes(_git_show_bytes(self.root, f"{commit}:tests/sweep_requirements.py"), commit)
        out = self.out / "trace" / commit[:8]
        out.mkdir(parents=True, exist_ok=True)
        with _clean_checkout(self.root, commit) as tree:
            result = run_suite(plan(suite, sandbox=self.sandbox, reqs=reqs, root=tree), root=tree, out=out,
                               timeout=self.timeout, reqs=reqs)
        if result.status == "INTERRUPTED":
            raise _Interrupted(signal.SIGTERM)
        if self._base_passes(result):
            return False
        now = self.different_failures.get(Path(suite).stem)
        return now is None or _normalized_failure(result) == _normalize_failure_line(now[0])


def budget(suites: int, jobs: int, timeout: float, *, against: bool = False) -> float:
    """How long this sweep's own guards let it run: every round of `jobs` suites up to `timeout`, twice for a retry
    (three times when comparing red suites against a base), and one more `timeout` of margin (SYRD-882)."""
    rounds = math.ceil(max(1, suites) / max(1, jobs))
    return rounds * timeout * (3 if against else 2) + timeout


def declare(suites: int, jobs: int, timeout: float, argv: list[str], *,
            against: bool = False) -> execution_lease.SessionLease | None:
    """Declare this sweep's budget for its session, unless one already stands; say what the board will hold it to."""
    own = execution_lease.SessionLease()
    wanted = budget(suites, jobs, timeout, against=against)
    honoured, cap = execution_lease.capped(wanted)
    if own.standing():
        print("sweep: this session already declares its budget to the board; leaving it as it is", file=sys.stderr)
        return None
    try:
        declared = own.declare(wanted, hard=False, label=f"sweep of {suites} suites", run="",
                               command=execution_lease.sanitize_command([Path(sys.argv[0]).name, *argv]))
    except OSError as exc:
        print(f"sweep: the board will not see this sweep's budget ({exc})", file=sys.stderr)
        return None
    if declared is None:
        return None
    print(f"sweep: told the board to expect up to {wanted:.0f}s ({suites} suites, {jobs} jobs, {timeout:g}s each, a retry)"
          + (f", capped at its {cap:.0f}s" if honoured < wanted else ""), file=sys.stderr)
    return own


def _print_result(result: Result) -> None:
    where = result.plan.where + (f" ({result.plan.why})" if result.plan.why else "")
    ended = sweep_failures.ending_of(result) if result.status != "PASS" else ""  # how a red one ended (SYRD-1313)
    how = f": {ended}" if ended else ""
    print(f"{Path(result.plan.suite).stem} {result.status} {where} {result.seconds:.0f}s{how}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("suites", nargs="*")
    parser.add_argument("--all", action="store_true", help="run every tests/*_test.py and tests/*_test.sh in one pool")
    parser.add_argument("--against", metavar="COMMIT", default=None,
                        help="rerun red suites on a clean checkout of COMMIT and classify each red suite")
    parser.add_argument("--no-base-cache", action="store_true",
                        help="ignore saved base results and rerun red suites on --against")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--jobs", type=int, default=None,
                        help="number of parallel suites (default: chosen from cores and current load)")
    parser.add_argument("--timeout", type=float, default=1500)
    parser.add_argument("--no-sandbox", action="store_true")
    parser.add_argument("--affected", action="store_true",
                        help="pick the suites that are changed, name a changed file or guard the checkout, and say why; "
                        "those that only open one wait for the next batch unless --wide")
    parser.add_argument("--list", action="store_true", help="with --affected: print the pick and stop")
    parser.add_argument("--wide", action="store_true",
                        help="with --affected: take the suites that only open or reach a changed file too")
    parser.add_argument("--since", metavar="COMMIT", default=None,
                        help="--all --against COMMIT, and name the commit that broke each broken suite")
    parser.add_argument("--record", action="store_true",
                        help="keep what each passing suite opened, for --affected to pick by")
    sweep_coverage.add_arguments(parser)
    parser.add_argument("--report", type=Path, default=None, metavar="FILE",
                        help="also write what came of each suite as JSON (sweep_batch reads it)")
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(raw_argv)
    sweep_trace.check_arguments(parser, args)
    if os.geteuid() == 0:
        raise SystemExit("sweep: refusing to run as root; guard-only suites are never run as root (SYRD-808)")

    _cancel.clear()
    root = args.root.resolve()
    commit, tree, dirty = _git_info(root)
    base_commit = _resolve_commit(root, args.against) if args.against else None
    reqs = _requirements_for(root)
    if (args.record or args.record_functions) and (commit is None or dirty):
        raise SystemExit("sweep: --since, --record and --record-functions need a committed tree")
    since = sweep_trace.commits_since(root, base_commit) if args.since else []
    records_path = default_base_cache_dir().parent / "sweep-reads.json"
    functions_path = args.functions_file or sweep_coverage.default_functions_path(default_base_cache_dir())
    excluded, picked, func_picked = [], None, None
    if args.affected:
        everything, excluded = discover_all(root, reqs=reqs)
        read_records = sweep_trace.load_records(records_path)
        picked = sweep_pick.pick(root, base_commit, everything, read_records, wide=args.wide)
        if args.by_function:
            func_picked = sweep_coverage.pick_by_function(
                root, base_commit, everything, sweep_coverage.load_function_records(functions_path),
                read_records, today=picked)
        suite_names = list(picked.taken)
    elif args.all:
        suite_names, excluded = discover_all(root, reqs=reqs)
    else:
        suite_names = list(args.suites)

    out = args.out or Path(tempfile.mkdtemp(prefix="sweep-logs."))
    out.mkdir(parents=True, exist_ok=True)
    plans = [plan(suite, sandbox=not args.no_sandbox, reqs=reqs, root=root) for suite in suite_names]

    large = len(plans) >= turn_suites()
    if args.jobs is None:
        jobs = choose_turn_jobs() if large else choose_jobs()
        print(f"sweep: chose {jobs} jobs", flush=True)
    else:
        jobs = max(1, args.jobs)
    if picked is not None:
        loaded_times = load_times(default_times_path())
        lines = sweep_trace.describe(picked, seconds=loaded_times, jobs=jobs, untimed=UNTIMED_SECONDS)
        if func_picked is not None:
            lines += sweep_coverage.describe_by_function(func_picked, seconds=loaded_times, jobs=jobs, untimed=UNTIMED_SECONDS)
        for line in lines:
            print(line, flush=True)
        if args.list or not plans:
            return 0

    sweep_scratch.clean_up(root)
    interrupted: list[int] = []
    prev_handlers: dict[int, object] = {}
    is_main = threading.current_thread() is threading.main_thread()
    if is_main:
        def _on_signal(signum: int, _frame: object) -> None:
            if not interrupted:
                interrupted.append(signum)
                _cancel.set()
                raise _Interrupted(signum)

        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _on_signal)

    own = None
    comparison: _Comparison | None = None
    results_by_suite: dict[str, Result] = {}
    could_not_run: dict[str, list[str]] = {}
    runnable_failed: list[Result] = []
    not_run: list[str] = []  # missing what only a pane gives
    times_path = default_times_path()
    recorder, func_recorder, blamed = None, None, {}
    try:
        with host_turn(len(plans), root, argv=raw_argv) if large else contextlib.nullcontext(0.0) as waited:
            own = declare(len(plans), jobs, args.timeout, raw_argv, against=base_commit is not None)
            started = time.monotonic()
            needed_reqs = {req for p in plans for req in _suite_requirements(reqs, p.suite)}
            available_reqs = probe_requirements(needed_reqs)
            scheduler = Scheduler(jobs, drain=_drain_active)
            if base_commit is not None:
                comparison = _Comparison(scheduler, root=root, base_commit=base_commit, out=out, timeout=args.timeout,
                                         sandbox=not args.no_sandbox, reqs=reqs, use_base_cache=not args.no_base_cache)

            def first_pass_done(result: Result) -> None:
                if result.status == "INTERRUPTED":
                    return
                results_by_suite[result.plan.suite] = result
                _print_result(result)
                if result.status not in ("FAIL", "TIMEOUT"):
                    return
                missing = _missing_requirement(reqs, result.plan.suite, available_reqs)
                if missing:
                    could_not_run.setdefault(missing, []).append(Path(result.plan.suite).stem)
                    return
                runnable_failed.append(result)
                if comparison is not None:
                    comparison.red(result)

            func_recorder = sweep_coverage.FunctionRecorder(functions_path, commit) if args.record_functions else None

            def run_here(plan_: Plan, tree_: Path = root, watch: "ReadWatch | None" = None) -> Result:
                cov_out: dict[str, object] | None = {} if func_recorder is not None else None
                res = run_suite(plan_, root=tree_, out=out, timeout=args.timeout, reqs=reqs, watch=watch,
                                record_functions=cov_out)
                if func_recorder is not None and cov_out is not None and _Comparison._base_passes(res):
                    func_recorder.record(plan_.suite, cov_out)
                return res
            if args.record:
                checkouts = sweep_trace.Checkouts(lambda: _clean_checkout(root, commit))
                recorder = sweep_trace.Recorder(records_path, commit, checkouts, run_here, _Comparison._base_passes)
            first_run = recorder.run if recorder is not None else run_here
            times = load_times(times_path)
            for p in plans:  # longest first; one never timed goes after the long ones and before the short
                missing = _missing_requirement(reqs, p.suite, available_reqs)
                if missing in sweep_needs.PROBES:
                    not_run.append(Path(p.suite).stem)
                    could_not_run.setdefault(missing, []).append(not_run[-1])
                    print(f"{not_run[-1]} NOT RUN could not run here: {missing}", flush=True)
                    continue
                scheduler.add(times.get(p.suite, UNTIMED_SECONDS), lambda p=p: first_run(p), first_pass_done)
            scheduler.run()
            if comparison is not None:
                comparison.finish()
                if args.since:
                    broken = comparison.verdicts["broken here"] + comparison.verdicts["new here"]
                    stems = {Path(p.suite).stem: p.suite for p in plans}
                    blamed = sweep_trace.trace(root, since, [stems[name] for name in broken], comparison.bad_at)
    except _Interrupted as exc:
        _drain_active()
        return 128 + exc.signum
    except KeyboardInterrupt:
        _drain_active()
        return 130
    finally:
        if comparison is not None:
            comparison.close()
        if recorder is not None:
            recorder.checkouts.close()
            recorder.save()
        if func_recorder is not None:
            func_recorder.save()
        save_times(times_path, results_by_suite.values())
        if own is not None:
            own.withdraw()
        if is_main:
            for sig, handler in prev_handlers.items():
                signal.signal(sig, handler)

    results = [results_by_suite[p.suite] for p in plans if p.suite in results_by_suite]
    for names in could_not_run.values():
        names.sort()
    verdicts = comparison.verdicts if comparison is not None else None
    elapsed = time.monotonic() - started
    sweep_failures.print_summary(results=results, excluded=excluded, out=out, jobs=jobs, elapsed=elapsed,
                                 commit=commit, tree=tree, dirty=dirty, base_commit=base_commit, verdicts=verdicts,
                                 verdicts_order=VERDICTS,
                                 different_failures=comparison.different_failures if comparison else None,
                                 drift_only=comparison.drift_only if comparison else None, could_not_run=could_not_run,
                                 not_run=len(not_run),
                                 reused_base=comparison.reused_base if comparison else 0,
                                 reused_earlier=comparison.reused_earlier if comparison else 0, waited=waited)
    for suite, culprit in blamed.items():
        print(f"sweep: {Path(suite).stem} was broken by {culprit}")
    if args.report is not None:
        sweep_failures.write_report(args.report, results, comparison, could_not_run, blamed, [name for name, _ in excluded])
    if not_run:
        print(f"sweep: run from a role pane what could not run here ({len(not_run)}):")
        print(f"sweep:   {sweep_needs.pane_command(ROOT, root, base_commit, not_run)}")
    if verdicts is not None:
        return 1 if (verdicts["broken here"] or verdicts["new here"]) else 0
    return 1 if runnable_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
