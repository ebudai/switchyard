#!/usr/bin/env python3
"""A cold sweep: each named suite (or `--all`) run where it can work, from nothing of the invoking pane (SYRD-815).

    python3 tests/sweep.py [--root TREE] [--out DIR] [--jobs N] [--timeout SECONDS] [--no-sandbox]
                           [--against COMMIT] [--no-base-cache] (--all | SUITE...)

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
Each suite's output goes to DIR/<name>.log; one line per suite is printed, then a summary. Without `--against`, the
exit status is 1 when any suite failed.

With `--against COMMIT` (SYRD-1041), only red suites are rerun on a clean temporary checkout of COMMIT (placed beside
`--root` when writable so `/tmp`-isolated suites still see the checkout, and always removed when done, including on
interrupt). When both trees fail with different final output lines (after stripping paths, hashes and numbers), the
suite is rerun alone on the base and on the candidate; if the failure still differs it is reported as **broken here**
with both lines printed rather than hidden as **also red there**. Each red suite is reported as one of:
- **broken here**: passes there, fails here twice (or fails here twice with a different failure than on the base);
- **also red there**;
- **new here**: the suite does not exist there;
- **passed on rerun**.
A red suite whose declared requirement in `tests/sweep_requirements.py` (`REQUIRES`) is missing according to a
once-per-run probe is reported in its own **could not run here** list with that requirement, never as **also red
there**, and does not change the exit status (SYRD-1064). The exit status is non-zero only when something is broken
here, or a new suite is red. It never runs as root: guard-only suites (SYRD-808) are not for a sweep that does.

The sweep tells the board how long its own guards let it run (SYRD-882): ceil(suites / jobs) x timeout, twice for a
retry, plus one more timeout, declared for its session as `switchyard-bounded --expect` declares one, and withdrawn
when it ends. So the Director hears only of a sweep that outlives its own guard -- a hang -- not of every long healthy
one. A declaration already standing for the session (an outer `switchyard-bounded`) is left as it is.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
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

PATH = "/usr/local/bin:/usr/bin:/bin"
LIVE_PANE_STORES = ("TICKET_BOARD_PANE_SESSION_DIR", "TICKET_BOARD_PANE_STATE_DIR")
VERDICTS = ("broken here", "new here", "also red there", "passed on rerun")
BASE_CACHE_SCHEMA = 1
MAX_CACHED_BASES = 8
_ABS_PATH_RE = re.compile(r"(?:(?<=^)|(?<=[\s'\"(\[{=:,]))/[^\s'\"()\[\]{},:;]+")
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{7,}\b")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_alone = threading.Lock()  # a retry runs with nothing else running
_procs_lock = threading.RLock()
_active_procs: set[subprocess.Popen] = set()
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
    "a second uid in a user namespace": _probe_second_uid_userns,
    "root": _probe_root,
    "the claude-sdk package": _probe_claude_sdk,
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
    root = Path(tempfile.mkdtemp(prefix="sweep.", dir="/tmp"))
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


def _git_common_dir(root: Path) -> Path | None:
    """Common `.git` directory for `root` (resolving linked worktree `.git` files), or None."""
    dot_git = root / ".git"
    if dot_git.is_dir():
        return dot_git.resolve()
    if not dot_git.is_file():
        return None
    try:
        line = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    if not line.startswith("gitdir:"):
        return None
    raw = line.partition(":")[2].strip()
    gitdir = Path(raw).resolve() if os.path.isabs(raw) else (root / raw).resolve()
    commondir = gitdir / "commondir"
    if commondir.is_file():
        try:
            rel = commondir.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return gitdir
        return Path(rel).resolve() if os.path.isabs(rel) else (gitdir / rel).resolve()
    return gitdir


def sandbox_argv(plan_: Plan, scratch: Path, root: Path, *, bwrap: str = "bwrap") -> list[str]:
    env = base_env(scratch)
    extra_ro: list[str] = []
    common = _git_common_dir(root)
    if common is not None:
        resolved_root = root.resolve()
        if not common.is_relative_to(resolved_root) and (
                common.is_relative_to(Path("/tmp")) or common.is_relative_to(Path("/run"))):
            # When the repository itself lives under /tmp or /run (e.g. a temporary clone), --tmpfs hides the
            # shared .git directory that a linked worktree points to; expose it read-only just as --ro-bind / /
            # already does for repositories outside /tmp.
            extra_ro = ["--ro-bind", str(common), str(common)]
    return [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/run", "--tmpfs", "/tmp",
            *extra_ro, "--bind", str(root), str(root), "--bind", str(scratch), str(scratch),
            "--unshare-net", "--unshare-pid", "--die-with-parent", "--new-session", "--chdir", str(root),
            "env", "-i", *[f"{key}={value}" for key, value in env.items()], *command(plan_)]


def _drain_active(grace: float = 2.0) -> None:
    with _procs_lock:
        _cancel.set()
        procs = list(_active_procs)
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


def run_once(plan_: Plan, *, root: Path, log: Path, timeout: float,
             reqs: types.ModuleType | None = None) -> str:
    if _cancel.is_set():
        return "INTERRUPTED"
    scratch = _scratch()
    try:
        if plan_.where == "sandbox":
            argv, env = sandbox_argv(plan_, scratch, root), {"PATH": PATH}
        else:
            argv, env = command(plan_), host_env(plan_, scratch, root, reqs=reqs)
        with log.open("w", encoding="utf-8") as out:
            out.write(f"# {plan_.suite}: {plan_.where}{' (' + plan_.why + ')' if plan_.why else ''}\n")
            out.flush()
            with _procs_lock:
                if _cancel.is_set():
                    return "INTERRUPTED"
                proc = subprocess.Popen(argv, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                        stderr=subprocess.STDOUT)
                _active_procs.add(proc)
            try:
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    try:
                        proc.terminate()
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                        except OSError:
                            pass
                        proc.wait(timeout=5)
                    return "TIMEOUT"
            finally:
                with _procs_lock:
                    _active_procs.discard(proc)
        if _cancel.is_set():
            return "INTERRUPTED"
        return "PASS" if proc.returncode == 0 else "FAIL"
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def run_suite(plan_: Plan, *, root: Path, out: Path, timeout: float,
              reqs: types.ModuleType | None = None, allow_retry: bool = True) -> Result:
    started = time.monotonic()
    active_reqs = sweep_requirements if reqs is None else reqs
    log = out / f"{Path(plan_.suite).stem}.log"
    status = run_once(plan_, root=root, log=log, timeout=timeout, reqs=active_reqs)
    if allow_retry and status in ("FAIL", "TIMEOUT") and not _cancel.is_set() and _load_sensitive(active_reqs, plan_.suite):
        with _alone:
            if not _cancel.is_set():
                first = log.read_text(encoding="utf-8", errors="replace")
                retry = log.with_suffix(".retry.log")
                retry_status = run_once(plan_, root=root, log=retry, timeout=timeout, reqs=active_reqs)
                if retry_status == "PASS":
                    status = "PASS-ON-RETRY"
                    log.write_text(first + "\n# retried alone (load-sensitive): passed; see the .retry.log\n")
                elif retry_status == "INTERRUPTED":
                    status = "INTERRUPTED"
    return Result(plan_, status, time.monotonic() - started, log)


def _run_pool(plans: list[Plan], *, root: Path, out: Path, jobs: int, timeout: float,
              reqs: types.ModuleType, on_result=None) -> list[Result]:
    results_by_suite: dict[str, Result] = {}
    pool = ThreadPoolExecutor(max(1, jobs))
    try:
        futures = {pool.submit(run_suite, p, root=root, out=out, timeout=timeout, reqs=reqs): p for p in plans}
        for future in as_completed(futures):
            result = future.result()
            results_by_suite[result.plan.suite] = result
            if on_result is not None and result.status != "INTERRUPTED":
                on_result(result)
    except BaseException:
        _drain_active()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        pool.shutdown(wait=True)
    return [results_by_suite[p.suite] for p in plans if p.suite in results_by_suite]


def _log_without_drift(result: Result) -> tuple[list[str], bool]:
    """Meaningful log lines excluding any `test boundary: LIVE DRIFT` block, and whether drift occurred."""
    try:
        raw_lines = result.log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return [], False
    kept: list[str] = []
    had_drift = False
    in_drift = False
    for raw in raw_lines:
        stripped = raw.strip()
        if stripped.startswith("test boundary: LIVE DRIFT"):
            had_drift = True
            in_drift = True
            continue
        if in_drift:
            if raw.startswith("  ") or not stripped:
                continue
            in_drift = False
        if not stripped or stripped.startswith(f"# {result.plan.suite}:") or stripped.startswith("# retried alone"):
            continue
        kept.append(stripped)
    return kept, had_drift


def _is_drift_only(result: Result) -> bool:
    """True when the suite's own checks printed an ok line and only `LIVE DRIFT` made it exit non-zero."""
    if result.status != "FAIL":
        return False
    lines, had_drift = _log_without_drift(result)
    if not had_drift or not lines:
        return False
    stem = Path(result.plan.suite).stem
    return bool(re.match(rf"^{re.escape(stem)}:\s+(?:ok\b|\d+\s+checks?\s+ok\b)", lines[-1]))


def _failure_line(result: Result) -> str:
    """Last meaningful output line excluding any `LIVE DRIFT` block, or 'TIMEOUT'."""
    if result.status == "TIMEOUT":
        return "TIMEOUT"
    lines, _had_drift = _log_without_drift(result)
    return lines[-1] if lines else ""


def _normalize_failure_line(line: str) -> str:
    """Normalize a failure line by stripping absolute paths, hex hashes and numbers."""
    text = _ABS_PATH_RE.sub("<path>", line)
    text = _HEX_RE.sub("<hex>", text)
    text = _NUM_RE.sub("<num>", text)
    return " ".join(text.split())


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


def _remove_own_worktree_entry(root: Path, parent: Path, checkout: Path) -> None:
    """Remove only this checkout's worktree admin entry if `worktree remove` did not, never pruning others."""
    common = _git_common_dir(root)
    worktrees_dir = common / "worktrees" if common is not None else None
    if worktrees_dir is None or not worktrees_dir.is_dir():
        return
    resolved_parent = parent.resolve()
    resolved_dot_git = (checkout / ".git").resolve()
    for entry in list(worktrees_dir.iterdir()):
        gitdir_file = entry / "gitdir"
        if not gitdir_file.is_file():
            continue
        try:
            target = Path(gitdir_file.read_text(encoding="utf-8", errors="replace").strip()).resolve()
        except OSError:
            continue
        if target == resolved_dot_git or target.is_relative_to(resolved_parent):
            shutil.rmtree(entry, ignore_errors=True)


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
    parent_base = root.parent if root.parent.is_dir() and os.access(root.parent, os.W_OK | os.X_OK) else Path("/tmp")
    parent = Path(tempfile.mkdtemp(prefix=".sweep-against.", dir=str(parent_base)))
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
        if _cancel.is_set():
            raise _Interrupted(signal.SIGTERM)
        if proc.returncode != 0:
            detail = (stderr or stdout).strip()
            raise SystemExit(f"sweep: git worktree add failed for {commit}: {detail}")
        checkout.chmod(0o755)
        yield checkout
    finally:
        subprocess.run(["git", "-C", str(root), "worktree", "remove", "--force", str(checkout)],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        _remove_own_worktree_entry(root, parent, checkout)
        shutil.rmtree(parent, ignore_errors=True)


def choose_jobs(*, cpus: int | None = None, load: float | None = None) -> int:
    """Choose a job count from core count and 1-minute load (~16 alone on 32 cores, floor 8 on 32 cores)."""
    total = max(1, cpus if cpus is not None else (os.cpu_count() or 1))
    if load is None:
        try:
            current = os.getloadavg()[0]
        except (AttributeError, OSError):
            current = 0.0
    else:
        current = max(0.0, float(load))
    floor = max(1, total // 4)
    free = max(0.0, total - current)
    return max(floor, min(total, int(round(free / 2.0))))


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
    return _file_sha256(Path(__file__).resolve())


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
    canonical = json.dumps(key, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = _bytes_sha256(canonical)[:24]
    stem = Path(str(key["suite"])).stem
    return cache_dir / base_tree / f"{stem}-{digest}.json"


def _load_base_cache(cache_dir: Path, base_tree: str, key: dict[str, object], plan_: Plan,
                     out_log: Path) -> Result | None:
    path = _base_cache_path(cache_dir, base_tree, key)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("key") != key:
        return None
    status = data.get("status")
    log_text = data.get("log")
    if status not in ("PASS", "PASS-ON-RETRY", "FAIL", "TIMEOUT") or not isinstance(log_text, str):
        return None
    try:
        out_log.parent.mkdir(parents=True, exist_ok=True)
        out_log.write_text(log_text, encoding="utf-8")
    except OSError:
        return None
    try:
        os.utime(path.parent, None)
    except OSError:
        pass
    seconds = float(data.get("seconds", 0.0)) if isinstance(data.get("seconds"), (int, float)) else 0.0
    return Result(plan_, status, seconds, out_log)


def _save_base_cache(cache_dir: Path, base_tree: str, key: dict[str, object], result: Result) -> None:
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
    }
    target = _base_cache_path(cache_dir, base_tree, key)
    tmp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                         prefix=".tmp.", suffix=".json", delete=False) as handle:
            tmp_path = Path(handle.name)
            json.dump(payload, handle, sort_keys=True)
        os.replace(tmp_path, target)
        tmp_path = None
        os.utime(target.parent, None)
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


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


def compare_against(failed: list[Result], *, root: Path, base_commit: str, out: Path, jobs: int, timeout: float,
                    sandbox: bool, reqs: types.ModuleType, use_base_cache: bool = True,
                    base_cache_dir: Path | None = None) -> tuple[dict[str, list[str]], dict[str, tuple[str, str]], list[str], int]:
    """Classify every red suite against a clean checkout of `base_commit`, reusing saved base results when safe."""
    verdicts: dict[str, list[str]] = {label: [] for label in VERDICTS}
    different_failures: dict[str, tuple[str, str]] = {}
    drift_only: list[str] = []
    reused_base = 0
    if not failed:
        return verdicts, different_failures, drift_only, reused_base

    base_tree = _git_stdout(root, "rev-parse", "--verify", f"{base_commit}^{{tree}}") or ""
    cache_dir = default_base_cache_dir() if base_cache_dir is None else base_cache_dir
    sweep_hash = _sweep_tool_hash()
    reqs_bytes = _git_show_bytes(root, f"{base_commit}:tests/sweep_requirements.py")
    reqs_hash = _bytes_sha256(reqs_bytes) if reqs_bytes is not None else ""
    preview_reqs = _requirements_from_bytes(reqs_bytes, base_commit)

    missing_suites: set[str] = set()
    base_results: dict[str, Result] = {}
    to_run_suites: list[Result] = []
    cache_keys: dict[str, dict[str, object]] = {}
    against_out = out / "against"

    for result in failed:
        if not _git_object_exists(root, f"{base_commit}:{result.plan.suite}"):
            missing_suites.add(result.plan.suite)
            continue
        preview_plan = plan(result.plan.suite, sandbox=sandbox, reqs=preview_reqs)
        key = _base_cache_key(base_tree=base_tree, suite=preview_plan.suite, where=preview_plan.where,
                              sweep_hash=sweep_hash, reqs_hash=reqs_hash, timeout=timeout)
        cache_keys[result.plan.suite] = key
        if use_base_cache and base_tree:
            cached_log = against_out / f"{Path(preview_plan.suite).stem}.log"
            cached = _load_base_cache(cache_dir, base_tree, key, preview_plan, cached_log)
            if (cached is not None
                    and cached.status in ("FAIL", "TIMEOUT")
                    and not _is_drift_only(cached)
                    and not _is_drift_only(result)
                    and _normalize_failure_line(_failure_line(result)) == _normalize_failure_line(_failure_line(cached))):
                base_results[result.plan.suite] = cached
                reused_base += 1
                continue
        to_run_suites.append(result)

    if to_run_suites:
        with _clean_checkout(root, base_commit) as base_root:
            base_reqs = _requirements_for(base_root)
            base_plans: list[Plan] = []
            base_plan_map: dict[str, Plan] = {}
            for result in to_run_suites:
                if (base_root / result.plan.suite).is_file():
                    base_plan = plan(result.plan.suite, sandbox=sandbox, reqs=base_reqs, root=base_root)
                    base_plans.append(base_plan)
                    base_plan_map[result.plan.suite] = base_plan
                    cache_keys[result.plan.suite] = _base_cache_key(
                        base_tree=base_tree, suite=base_plan.suite, where=base_plan.where,
                        sweep_hash=sweep_hash, reqs_hash=reqs_hash, timeout=timeout,
                    )
                else:
                    missing_suites.add(result.plan.suite)
            if base_plans:
                against_out.mkdir(parents=True, exist_ok=True)
                for base_result in _run_pool(base_plans, root=base_root, out=against_out, jobs=jobs, timeout=timeout,
                                             reqs=base_reqs):
                    base_results[base_result.plan.suite] = base_result
                    # Save PASS immediately; red results (FAIL/TIMEOUT) are only saved after a second base run
                    # confirms the same failure line so a one-off load flake or timeout is never stored as a fact.
                    if base_tree and base_result.status in ("PASS", "PASS-ON-RETRY"):
                        _save_base_cache(cache_dir, base_tree, cache_keys[base_result.plan.suite], base_result)
                # Confirm red base results with a second run in the pool (for suites whose failure line already
                # matched the candidate) or alone (for suites with differing failure lines or base drift).
                confirm_plans: list[Plan] = []
                rerun_alone_suites: list[Result] = []
                for result in sorted(to_run_suites, key=lambda r: Path(r.plan.suite).stem):
                    base_result = base_results.get(result.plan.suite)
                    if base_result is None or base_result.status not in ("FAIL", "TIMEOUT"):
                        continue
                    if (_is_drift_only(base_result)
                            or _normalize_failure_line(_failure_line(result)) != _normalize_failure_line(_failure_line(base_result))):
                        rerun_alone_suites.append(result)
                    else:
                        confirm_plans.append(base_plan_map[result.plan.suite])
                if confirm_plans:
                    confirm_out = out / "against-confirm"
                    confirm_out.mkdir(parents=True, exist_ok=True)
                    for confirmed in _run_pool(confirm_plans, root=base_root, out=confirm_out, jobs=jobs,
                                               timeout=timeout, reqs=base_reqs):
                        if confirmed.status == "INTERRUPTED":
                            raise _Interrupted(signal.SIGTERM)
                        first = base_results[confirmed.plan.suite]
                        if confirmed.status in ("PASS", "PASS-ON-RETRY"):
                            # First base run was a flake; do not treat as also red there.
                            base_results[confirmed.plan.suite] = confirmed
                            if base_tree:
                                _save_base_cache(cache_dir, base_tree, cache_keys[confirmed.plan.suite], confirmed)
                        elif (confirmed.status in ("FAIL", "TIMEOUT")
                                and not _is_drift_only(confirmed)
                                and (confirmed.status == "TIMEOUT") == (first.status == "TIMEOUT")
                                and _normalize_failure_line(_failure_line(confirmed)) == _normalize_failure_line(_failure_line(first))):
                            base_results[confirmed.plan.suite] = confirmed
                            if base_tree:
                                _save_base_cache(cache_dir, base_tree, cache_keys[confirmed.plan.suite], confirmed)
                base_rerun_out = out / "against-rerun"
                for result in rerun_alone_suites:
                    if _cancel.is_set():
                        raise _Interrupted(signal.SIGTERM)
                    first = base_results[result.plan.suite]
                    base_rerun_out.mkdir(parents=True, exist_ok=True)
                    base_alone = run_suite(base_plan_map[result.plan.suite], root=base_root, out=base_rerun_out,
                                           timeout=timeout, reqs=base_reqs, allow_retry=False)
                    if base_alone.status == "INTERRUPTED":
                        raise _Interrupted(signal.SIGTERM)
                    base_results[result.plan.suite] = base_alone
                    if base_tree:
                        if base_alone.status in ("PASS", "PASS-ON-RETRY"):
                            _save_base_cache(cache_dir, base_tree, cache_keys[result.plan.suite], base_alone)
                        elif (base_alone.status in ("FAIL", "TIMEOUT")
                                and not _is_drift_only(first)
                                and not _is_drift_only(base_alone)
                                and (base_alone.status == "TIMEOUT") == (first.status == "TIMEOUT")
                                and _normalize_failure_line(_failure_line(base_alone)) == _normalize_failure_line(_failure_line(first))):
                            _save_base_cache(cache_dir, base_tree, cache_keys[result.plan.suite], base_alone)

    if base_tree:
        _prune_base_cache(cache_dir, base_tree)

    rerun_out = out / "rerun"
    for result in sorted(failed, key=lambda r: Path(r.plan.suite).stem):
        if _cancel.is_set():
            raise _Interrupted(signal.SIGTERM)
        stem = Path(result.plan.suite).stem
        if result.plan.suite in missing_suites:
            rerun_out.mkdir(parents=True, exist_ok=True)
            rerun = run_suite(result.plan, root=root, out=rerun_out, timeout=timeout, reqs=reqs, allow_retry=False)
            if rerun.status == "INTERRUPTED":
                raise _Interrupted(signal.SIGTERM)
            if rerun.status == "PASS":
                verdicts["passed on rerun"].append(stem)
            elif _is_drift_only(rerun):
                drift_only.append(stem)
            else:
                verdicts["new here"].append(stem)
            continue
        base_result = base_results[result.plan.suite]
        if base_result.status in ("PASS", "PASS-ON-RETRY") or _is_drift_only(base_result):
            rerun_out.mkdir(parents=True, exist_ok=True)
            rerun = run_suite(result.plan, root=root, out=rerun_out, timeout=timeout, reqs=reqs, allow_retry=False)
            if rerun.status == "INTERRUPTED":
                raise _Interrupted(signal.SIGTERM)
            if rerun.status == "PASS":
                verdicts["passed on rerun"].append(stem)
            elif _is_drift_only(rerun):
                drift_only.append(stem)
            else:
                verdicts["broken here"].append(stem)
            continue
        cand_line = _failure_line(result)
        base_line = _failure_line(base_result)
        if not _is_drift_only(result) and _normalize_failure_line(cand_line) == _normalize_failure_line(base_line):
            verdicts["also red there"].append(stem)
            continue
        rerun_out.mkdir(parents=True, exist_ok=True)
        rerun = run_suite(result.plan, root=root, out=rerun_out, timeout=timeout, reqs=reqs, allow_retry=False)
        if rerun.status == "INTERRUPTED":
            raise _Interrupted(signal.SIGTERM)
        if rerun.status == "PASS":
            verdicts["passed on rerun"].append(stem)
            continue
        if _is_drift_only(rerun):
            drift_only.append(stem)
            continue
        cand_line2 = _failure_line(rerun)
        if _normalize_failure_line(cand_line2) == _normalize_failure_line(base_line):
            verdicts["also red there"].append(stem)
        else:
            verdicts["broken here"].append(stem)
            different_failures[stem] = (cand_line2, base_line)
    return verdicts, different_failures, drift_only, reused_base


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
    print(f"{Path(result.plan.suite).stem} {result.status} {where} {result.seconds:.0f}s", flush=True)


def _print_summary(*, results: list[Result], excluded: list[tuple[str, str]], out: Path, jobs: int, elapsed: float,
                   commit: str | None, tree: str | None, dirty: bool, base_commit: str | None,
                   verdicts: dict[str, list[str]] | None,
                   different_failures: dict[str, tuple[str, str]] | None = None,
                   drift_only: list[str] | None = None,
                   could_not_run: dict[str, list[str]] | None = None,
                   reused_base: int = 0) -> None:
    if commit and tree:
        dirty_tag = " (dirty)" if dirty else ""
        base_part = f" base {base_commit}" if base_commit else ""
        print(f"sweep: commit {commit} tree {tree}{dirty_tag}{base_part} ({len(results)} suites, {jobs} jobs, {elapsed:.0f}s)")
    counts = {status: sum(r.status == status for r in results) for status in ("PASS", "PASS-ON-RETRY", "FAIL", "TIMEOUT")}
    counts_text = ", ".join(f"{n} {s.lower()}" for s, n in counts.items() if n) or "0 suites"
    print(f"sweep: {counts_text}; logs in {out}")
    if excluded:
        print(f"sweep: excluded ({len(excluded)}):")
        for name, reason in excluded:
            print(f"sweep:   {name}: {reason}")
    unrunnable = {req: sorted(names) for req, names in (could_not_run or {}).items() if names}
    total_unrunnable = sum(len(names) for names in unrunnable.values())
    if unrunnable:
        print(f"sweep: could not run here ({total_unrunnable}):")
        for req, names in unrunnable.items():
            print(f"sweep:   {req} ({len(names)}): {', '.join(names)}")
    if verdicts is not None and base_commit is not None:
        drifted = drift_only or []
        total_red = sum(len(names) for names in verdicts.values()) + len(drifted) + total_unrunnable
        headline = ", ".join(f"{len(verdicts[label])} {label}" for label in VERDICTS)
        if drifted:
            headline += f", {len(drifted)} drift only"
        if total_unrunnable:
            headline += f", {total_unrunnable} could not run here"
        print(f"sweep: against {base_commit[:12]} ({total_red} red): {headline}")
        diffs = different_failures or {}
        for label in VERDICTS:
            names = verdicts[label]
            if names:
                print(f"sweep:   {label} ({len(names)}): {', '.join(names)}")
                if label == "broken here":
                    for name in names:
                        if name in diffs:
                            here_line, there_line = diffs[name]
                            print(f"sweep:     {name} (different failure on base):")
                            print(f"sweep:       here:  {here_line}")
                            print(f"sweep:       there: {there_line}")
        if drifted:
            print(f"sweep:   drift only (checks passed) ({len(drifted)}): {', '.join(drifted)}")
        print(f"sweep: reused {reused_base} base result{'s' if reused_base != 1 else ''}")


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
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(raw_argv)
    if args.all and args.suites:
        parser.error("--all cannot be combined with named suites")
    if not args.all and not args.suites:
        parser.error("name at least one suite, or pass --all")
    if os.geteuid() == 0:
        raise SystemExit("sweep: refusing to run as root; guard-only suites are never run as root (SYRD-808)")

    jobs = choose_jobs() if args.jobs is None else max(1, args.jobs)
    if args.jobs is None:
        print(f"sweep: chose {jobs} jobs", flush=True)

    _cancel.clear()
    root = args.root.resolve()
    commit, tree, dirty = _git_info(root)
    base_commit = _resolve_commit(root, args.against) if args.against else None
    reqs = _requirements_for(root)
    excluded: list[tuple[str, str]] = []
    if args.all:
        suite_names, excluded = discover_all(root, reqs=reqs)
    else:
        suite_names = list(args.suites)

    out = args.out or Path(tempfile.mkdtemp(prefix="sweep-logs."))
    out.mkdir(parents=True, exist_ok=True)
    plans = [plan(suite, sandbox=not args.no_sandbox, reqs=reqs, root=root) for suite in suite_names]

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

    own = declare(len(plans), jobs, args.timeout, raw_argv, against=base_commit is not None)
    started = time.monotonic()
    try:
        needed_reqs = {req for p in plans for req in _suite_requirements(reqs, p.suite)}
        available_reqs = probe_requirements(needed_reqs)
        results = _run_pool(plans, root=root, out=out, jobs=jobs, timeout=args.timeout, reqs=reqs,
                            on_result=_print_result)
        failed = [r for r in results if r.status in ("FAIL", "TIMEOUT")]
        could_not_run: dict[str, list[str]] = {}
        runnable_failed: list[Result] = []
        for result in failed:
            missing = _missing_requirement(reqs, result.plan.suite, available_reqs)
            if missing:
                could_not_run.setdefault(missing, []).append(Path(result.plan.suite).stem)
            else:
                runnable_failed.append(result)
        for names in could_not_run.values():
            names.sort()
        verdicts: dict[str, list[str]] | None = None
        different_failures: dict[str, tuple[str, str]] = {}
        drift_only: list[str] = []
        reused_base = 0
        if base_commit is not None:
            verdicts, different_failures, drift_only, reused_base = compare_against(
                runnable_failed, root=root, base_commit=base_commit, out=out, jobs=jobs,
                timeout=args.timeout, sandbox=not args.no_sandbox, reqs=reqs,
                use_base_cache=not args.no_base_cache,
            )
    except _Interrupted as exc:
        _drain_active()
        return 128 + exc.signum
    except KeyboardInterrupt:
        _drain_active()
        return 130
    finally:
        if own is not None:
            own.withdraw()
        if is_main:
            for sig, handler in prev_handlers.items():
                signal.signal(sig, handler)

    elapsed = time.monotonic() - started
    _print_summary(results=results, excluded=excluded, out=out, jobs=jobs, elapsed=elapsed,
                   commit=commit, tree=tree, dirty=dirty, base_commit=base_commit, verdicts=verdicts,
                   different_failures=different_failures, drift_only=drift_only, could_not_run=could_not_run,
                   reused_base=reused_base)
    if verdicts is not None:
        return 1 if (verdicts["broken here"] or verdicts["new here"]) else 0
    return 1 if runnable_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
