"""The listener starts a project's test batch as a job of its own, and writes what it found (SYRD-1230).

A project that declares its test command has its batches run by a program:

    "batch_testing": {"every": 5, "run": "make test", "rerun": "...", "checks": [{"name": "...", "run": "..."}]}

`declared_commands` checks those words. `run`, on every listener pass, asks the board (`ticket_board.test_batch_run_state`,
pgu1141) what to do; what takes time is done on a thread of its own, so no notice waits for it:

- **Start.** The board says a batch is due, and why, or was asked for (`ticket-board-write batch-run`). It says so only while no
  work is paused and no batch runs. The listener records the batch, on main as its account's copy of the repository has it,
  and starts `scripts/test_batch_runner.py` with `systemd-run --user`: the project's own account, under no role's pane, and
  outside the listener's own unit, so neither waits for or ends with the other.
- **Look, first** (SYRD-1244). A finished ticket whose commit comes after main, as that copy has it, is in no batch of main.
  It must not make one due, or batches would follow each other for ever. Whenever one could be due, with a test command or
  without, `look` tells the board which tickets those are, and has main fetched again every LOOK_SECONDS while there are any.
- **Record.** The job knows nothing of the board. It leaves `result.json` in the batch's folder, and the listener gives that
  to the board in one write, which decides what it means and tells the Director once.
- **A job that is gone and left no result** -- killed, or ended by a restart of the machine -- was cut short, and the board
  is told that. It runs the same commit once more, as a new batch.
- **Take away.** The clones of a batch that is over go, and its job is stopped if it still runs: the Director ended the
  batch, or started another. Its logs stay.
- **Runs long** (SYRD-1248). Once the board says so, the Director is told once what the job is running, where it writes
  and how long it has written nothing. Nothing is stopped.
- **Old logs** (SYRD-1248). When a batch starts, the folders of the batches the board no longer needs are removed: not
  the last ten, the last that passed, or one with a failure not yet judged, and only folders this program made.

The project must be the listener's own account (`TICKET_BOARD_PROCESS_AUTHORITY`), with a user manager to start the job.
Where it is not, or a batch cannot be started for another reason, the board is given that reason (`note_cannot`): `batches`
and `batch-run` show it, a run that was asked for is answered with one notice, and the Director is told that a batch is due
as on a project without a test command (`batch_testing`).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from . import commit_cache, commit_cache_reader, commit_refresh, file_size_policy

PROGRAM = Path(__file__).resolve().parents[1] / "test_batch_runner.py"
WHOLE_RUN = "the whole run"
COMMAND_KEYS = frozenset({"run", "rerun", "checks"})
#: What an implementer picks a ticket's suites with (SYRD-1223). No program runs it, so it goes without `run` too.
PICK_KEY = "pick"
MAX_COMMAND = 1000
MAX_CHECKS = 10
#: The branches a batch is taken from, the first there is: the Publisher's mark, then main as published, then local.
MAIN_REFS = (commit_cache.INTEGRATION_REF, "refs/remotes/origin/main", "refs/heads/main")
#: A job is not looked for so soon after its batch was recorded: another listener may just be starting it.
START_SECONDS = 60.0
SYSTEMD_SECONDS = 30.0
#: How long the listener leaves it after it could not start a batch, and the Director is told that one is due instead.
RETRY_SECONDS = 60.0
#: How often main is fetched again while a finished ticket's commit is not in it, as the account's copy has it.
LOOK_SECONDS = 300.0


def declared_commands(declared: dict[str, Any], need: Any) -> None:
    """The test commands of `batch_testing`: one shell line each, `rerun` and `checks` only beside `run`, `pick` by itself."""
    def line(value: Any, what: str) -> None:
        need(isinstance(value, str) and value.strip() and len(value) <= MAX_COMMAND and value.isprintable(),
             f"batch_testing {what} must be one shell line of at most {MAX_COMMAND} characters")

    given = COMMAND_KEYS & set(declared)
    need(not given or "run" in declared, "batch_testing rerun and checks go with run, the command that runs all tests")
    for key in sorted((given - {"checks"}) | ({PICK_KEY} & set(declared))):
        line(declared[key], key)
    checks = declared.get("checks", [])
    need(isinstance(checks, list) and len(checks) <= MAX_CHECKS
         and all(isinstance(check, dict) and set(check) == {"name", "run"} for check in checks),
         f'batch_testing checks must be a list of at most {MAX_CHECKS} {{"name": ..., "run": ...}}')
    names = [check["name"] for check in checks]
    need(all(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}", name) and name != WHOLE_RUN
             for name in names) and len({name.lower() for name in names}) == len(names),
         "batch_testing checks each need a name of their own: letters, digits, spaces and ._-")
    for check in checks:
        line(check["run"], f"check {check['name']}")


# -- the repository -----------------------------------------------------------------------------------------------

def _readers(git_dirs: Any) -> list[commit_cache_reader.CacheReader]:
    found = []
    for git_dir in git_dirs or ():
        try:
            found.append(commit_cache_reader.cache_reader(Path(git_dir)))
        except (OSError, ValueError):
            continue
    return found


def main_tip(git_dirs: Any) -> tuple[str, str]:
    """The commit main is at, and its branch's name, as the account's copy of the repository has them; "" for neither."""
    for ref in MAIN_REFS:
        for reader in _readers(git_dirs):
            command, env = reader.git_command(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"])
            done = subprocess.run(command, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
            if done.returncode != 0:
                continue
            command, env = reader.git_command(["rev-parse", "--symbolic-full-name", ref])
            named = subprocess.run(command, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout.strip()
            branch = re.sub(r"^refs/(heads|remotes/[^/]+)/", "", named)
            return done.stdout.strip(), branch if branch and not branch.startswith("refs/") else "main"
    return "", ""


def holder(git_dirs: Any, commit: str) -> Path | None:
    """The repository that has `commit`."""
    for reader in _readers(git_dirs):
        command, env = reader.git_command(["cat-file", "-e", f"{commit}^{{commit}}"])
        if subprocess.run(command, env=env, stdin=subprocess.DEVNULL, capture_output=True).returncode == 0:
            return reader.git_dir
    return None


def comes_after(git_dirs: Any, batch: str, ticket: str) -> bool:
    """Whether the account's own copy of the repository shows the ticket's commit built on the batch's: later work."""
    if ticket.startswith(batch) or batch.startswith(ticket):
        return False
    for reader in _readers(git_dirs):
        try:
            return file_size_policy.merge_base(reader, batch, ticket) == batch
        except (OSError, ValueError, file_size_policy.ScanError):
            continue  # this repository does not have one of them; ask the next
    return False


def has_commit(git_dirs: Any, commit: str, other: str) -> bool | None:
    """Whether `commit` has `other` in its history, or is it; None when the account's own copy cannot tell (SYRD-1265)."""
    if other.startswith(commit) or commit.startswith(other):
        return True
    for reader in _readers(git_dirs):
        try:
            return file_size_policy.merge_base(reader, commit, other).startswith(other)
        except (OSError, ValueError, file_size_policy.ScanError):
            continue
    return None


# -- where a batch lives ------------------------------------------------------------------------------------------

def _root(environ: Any, variable: str, under_home: str, project: str) -> Path:
    base = str(environ.get(variable) or "").strip() or str(Path(environ.get("HOME") or Path.home()) / under_home)
    return Path(base) / "switchyard" / "test-batches" / project


def folder(environ: Any, project: str, number: int) -> Path:
    """What stays of a batch: job.json, result.json and logs/."""
    return _root(environ, "XDG_STATE_HOME", ".local/state", project) / str(number)


def clones(environ: Any, project: str, number: int) -> Path:
    """What goes when it is over. Not in /tmp or /var, which suites take for the host's own."""
    return _root(environ, "XDG_CACHE_HOME", ".cache", project) / str(number)


def unit(project: str, number: int) -> str:
    return f"switchyard-test-batch-{re.sub(r'[^A-Za-z0-9_-]', '-', project)}-{number}.service"


def _read(path: Path) -> dict[str, Any]:
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


# -- the listener's pass ------------------------------------------------------------------------------------------

def _value(row: Any) -> Any:
    value = None if row is None else (next(iter(row.values())) if isinstance(row, dict) else row[0])
    value = value.decode("utf-8") if isinstance(value, (bytes, bytearray)) else value
    return json.loads(value) if isinstance(value, str) and value[:1] in "{[" else value


def why_not(environ: Any) -> str:
    """Why this listener cannot run a batch itself, or ""."""
    if str(environ.get("TICKET_BOARD_PROCESS_AUTHORITY") or "").strip() != "1":
        return "this listener is not the project's own account"
    if not shutil.which("systemd-run", path=environ.get("PATH") or os.defpath):
        return "systemd-run is not installed"
    runtime = str(environ.get("XDG_RUNTIME_DIR") or "").strip()
    if not runtime or not (Path(runtime) / "systemd" / "private").exists():
        return "this account has no systemd user manager"
    return ""


def run(listener: Any, conn: Any, environ: Any = None) -> bool:
    """One pass. True when a program runs this project's batches, so the Director is not told that one is due."""
    environ = os.environ if environ is None else environ
    if not getattr(listener, "_batch_runs_present", False):
        listener._batch_runs_present = bool(_value(conn.execute(
            "SELECT to_regprocedure('ticket_board.test_batch_run_state()') IS NOT NULL").fetchone()))
        if not listener._batch_runs_present:
            return False
    state = _value(conn.execute("SELECT ticket_board.test_batch_run_state()::text").fetchone())
    state = look(listener, conn, state, environ)
    left = [number for number in state["over"] if clones(environ, listener.project, number).exists()]
    if not (state["declared"] or state["running"] or left):
        return False
    refused = why_not(environ)
    if refused:
        if getattr(listener, "_batch_runs_refused", "") != refused:
            listener.logger.warning("Test batches: this project's own cannot be started here: %s", refused)
        listener._batch_runs_refused = refused
        note_cannot(conn, state, refused)
        return False
    worker = getattr(listener, "_batch_runs_worker", None)
    trouble = getattr(listener, "_batch_runs_trouble", None)  # (when to try again, what was wrong)
    if trouble and not (state["next"] or state["running"]):
        # Nothing may be started now, say because the Director ran the due batch: the cause is not known to stand, and
        # the next run that is due or asked for finds out again (SYRD-1248).
        trouble = listener._batch_runs_trouble = None
    # A run that was asked for still waits through a pause, and the notice of why it cannot start stands on that cause: it
    # is left as it is until a start says otherwise, as by a listener that was just started and has not tried yet.
    if trouble or not state.get("asked"):
        note_cannot(conn, state, trouble[1] if trouble else "")
    due = state["next"] and (trouble is None or time.monotonic() >= trouble[0])
    if (worker is None or not worker.is_alive()) and (due or state["running"] or left):
        listener._batch_runs_worker = threading.Thread(target=work, args=(listener, state, left, environ),
                                                       name="ticket-board-test-batch", daemon=True)
        listener._batch_runs_worker.start()
    return bool(state["declared"]) and trouble is None


def repositories(listener: Any, environ: Any) -> tuple[Path, ...]:
    """The account's own copies of the repository, which the board verifies commits against."""
    from .publisher import board_commit_repositories

    return tuple(Path(path) for path in (getattr(listener, "batch_repositories", None)
                                         or board_commit_repositories(dict(environ))))


def look(listener: Any, conn: Any, state: dict[str, Any], environ: Any) -> dict[str, Any]:
    """Tell the board which finished tickets an existing batch's commit already contains (SYRD-1301) and which a batch
    of main would leave out (SYRD-1244), before it says that one is due or starts it. Returns what the board says then."""
    pending, cover_batches = state.get("pending") or {}, state.get("cover_batches") or []
    finished, judged = state.get("finished"), set(state.get("judged") or ())
    due_unasked = bool(state.get("next") and not state.get("asked"))
    if not ((pending and cover_batches) or finished or (due_unasked and judged)):
        return state
    now = time.monotonic()
    known = getattr(listener, "_batch_repositories_known", None)  # (until when, which): the board may have to be asked
    if known is None or now >= known[0]:
        try:
            found = repositories(listener, environ)
        except Exception as exc:  # then every one counts, and a start says the same trouble
            listener.logger.warning("Test batches: not known which tickets main has: %s", _first_line(exc))
            found = ()
        known = listener._batch_repositories_known = (now + RETRY_SECONDS, found)
    git_dirs = known[1]
    if pending and cover_batches:
        checked = getattr(listener, "_batch_uncovered_checked", None)
        if checked is None or len(checked) > 1000:
            checked = listener._batch_uncovered_checked = set()
        covered: dict[str, dict[str, Any]] = {}
        for ticket, at in pending.items():
            for batch in cover_batches:
                key = (ticket, at, batch["id"], batch["commit"])
                if key in checked:
                    continue
                contained = has_commit(git_dirs, batch["commit"], at)
                if contained is True:
                    covered[ticket] = {"batch": batch["id"], "commit": at}
                    break
                if contained is False:
                    checked.add(key)
        if covered:
            listener.logger.info("Test batches: covered by an existing batch: %s",
                                 ", ".join(f"{t} (batch {v['batch']})" for t, v in covered.items()))
            conn.execute("SELECT ticket_board.note_test_batch_covered(%s::jsonb)", (json.dumps(covered),))
            state = _value(conn.execute("SELECT ticket_board.test_batch_run_state()::text").fetchone())
            finished, judged = state.get("finished"), set(state.get("judged") or ())
            due_unasked = bool(state.get("next") and not state.get("asked"))
    tip = main_tip(git_dirs)[0]
    if not tip:
        return state
    if finished:
        ahead = {ticket: at for ticket, at in finished.items() if comes_after(git_dirs, tip, at)}
        if ahead and now >= getattr(listener, "_batch_look_again", now):
            listener._batch_look_again = now + LOOK_SECONDS
            threading.Thread(target=fetch_main, args=(listener, git_dirs), name="ticket-board-test-batch-look", daemon=True).start()
        if ahead != state["ahead"]:
            listener.logger.info("Test batches: Done and not in main at %s: %s", tip[:12], ", ".join(ahead) or "none")
            conn.execute("SELECT ticket_board.note_test_batch_ahead(%s::jsonb)", (json.dumps(ahead),))
            state = _value(conn.execute("SELECT ticket_board.test_batch_run_state()::text").fetchone())
            judged = set(state.get("judged") or ())
            due_unasked = bool(state.get("next") and not state.get("asked"))
    if due_unasked and tip in judged:
        # Never start a due batch on a commit a finished batch has already judged (SYRD-1301); re-fetch periodically.
        state = {**state, "next": None}
        if now >= getattr(listener, "_batch_look_again", now):
            listener._batch_look_again = now + LOOK_SECONDS
            threading.Thread(target=fetch_main, args=(listener, git_dirs), name="ticket-board-test-batch-look", daemon=True).start()
    return state


def fetch_main(listener: Any, git_dirs: tuple[Path, ...]) -> None:
    """Fetched by the listener's own refresh worker, the only one that fetches (SYRD-872); waits for its answer, bounded."""
    commit_refresh.ask(SimpleNamespace(commit_git_dirs=git_dirs, database_url=listener.conninfo))


def note_cannot(conn: Any, state: dict[str, Any], why: str) -> None:
    """Give the board why no batch can be run here, or "" when one can: only what it does not know yet."""
    if state["declared"] and ((why or None) != state["cannot"] or why and state["next"] and state["untold"]):
        conn.execute("SELECT ticket_board.note_test_batch_cannot(%s)", (why,))


def work(listener: Any, state: dict[str, Any], left: list[int], environ: Any) -> None:
    """What one pass found to do, in order; each failure is logged, and the next pass asks again."""
    try:
        for number in left:
            take_away(listener, number, environ)
        if not (state["running"] or state["next"]):
            return
        with listener.connector(listener.conninfo, **listener._connector_kwargs()) as conn:
            if state["running"]:
                watch(listener, conn, state["running"], environ)
                return
            try:
                start(listener, conn, state["next"], state["declared"], environ)
                listener._batch_runs_trouble = None
            except Exception as exc:
                listener._batch_runs_trouble = (time.monotonic() + RETRY_SECONDS, _first_line(exc))
                raise
            remove_old_logs(listener, conn, environ)  # folders come with a start, so this keeps them bounded
    except Exception as exc:  # logged, never fatal to the listener
        listener.logger.warning("Test batches: %s", _first_line(exc))


def _first_line(exc: BaseException) -> str:
    return str(exc).splitlines()[0] if str(exc) else type(exc).__name__


def _systemd(environ: Any, *argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), env=dict(environ), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=SYSTEMD_SECONDS)


def start(listener: Any, conn: Any, wanted: dict[str, Any], declared: dict[str, Any], environ: Any) -> int | None:
    """Record the batch the board wants now and start its job."""
    git_dirs = repositories(listener, environ)
    fetch_main(listener, git_dirs)  # without an answer in time, main is what the copy has
    tip, branch = main_tip(git_dirs)
    commit = wanted["commit"] or tip
    if not commit:
        raise RuntimeError(f"no main branch in {', '.join(map(str, git_dirs)) or 'any repository of the board'}, "
                           "so there is no commit to test")
    pending = [tuple(row.values()) if isinstance(row, dict) else tuple(row) for row in conn.execute(
        "SELECT ticket_id, commit_hash FROM ticket_board.test_batch_pending('passed')").fetchall()]
    pending = [tuple(cell.decode() if isinstance(cell, bytes) else cell for cell in row) for row in pending]
    covers = [ticket for ticket, at in pending if not comes_after(git_dirs, commit, at)]
    number = _value(conn.execute("SELECT ticket_board.start_test_batch_run(%s, %s)", (commit, covers)).fetchone())
    if number is None:
        return None  # paused, or started, since this pass asked
    # From here on a batch stands as running: whatever fails below leaves no result, and the next passes say so.
    batch = _value(conn.execute("SELECT ticket_board.test_batch_run_state()::text").fetchone())["running"] or {}
    listener.logger.info("Test batch %s: %s on %s, %s tickets", number, wanted["reason"], commit[:12], len(covers))
    if batch.get("id") != number:
        return number  # the Director ended it at once
    launch(listener, batch, declared, holder(git_dirs, commit), branch or "main", environ)
    return number


def launch(listener: Any, batch: dict[str, Any], declared: dict[str, Any], repository: Path | None, branch: str,
           environ: Any) -> None:
    """The batch's folder, new, and its job in it. A folder left by another board of this name is put aside."""
    number = batch["id"]
    kept, work_folder = folder(environ, listener.project, number), clones(environ, listener.project, number)
    kept.parent.mkdir(parents=True, exist_ok=True)
    if kept.exists():
        kept.rename(kept.with_name(f"{number}.before-{os.stat(kept).st_mtime_ns}"))
    (kept / "logs").mkdir(parents=True)
    (kept / "job.json").write_text(json.dumps({
        "batch": number, "started_at": batch["started_at"], "project": listener.project, "commit": batch["commit"],
        "base": batch["base"], "branch": branch, "repository": str(repository or ""), "folder": str(kept),
        "clones": str(work_folder), "run": declared["run"], "rerun": declared.get("rerun") or "",
        "checks": declared.get("checks") or []}, indent=1), encoding="utf-8")
    name = unit(listener.project, number)
    done = _systemd(
        environ, "systemd-run", "--user", "--quiet", "--collect", f"--unit={name}",
        f"--description=Switchyard test batch {number} of {listener.project}",
        # A weight, even the usual one, gives the job a cpu controller, which suites may need. One suite that runs out of
        # memory must not take the whole job with it.
        "--property=CPUWeight=100", "--property=OOMPolicy=continue",
        f"--property=StandardOutput=append:{kept / 'logs' / 'job.log'}",
        f"--property=StandardError=append:{kept / 'logs' / 'job.log'}",
        f"--working-directory={kept}", sys.executable, "-B", str(PROGRAM), str(kept / "job.json"))
    if done.returncode != 0:
        why = (done.stderr or done.stdout).strip().splitlines()[-1:] or [f"exit {done.returncode}"]
        (kept / "not-started").write_text(why[0], encoding="utf-8")
        listener.logger.warning("Test batch %s: its job did not start: %s", number, why[0])


def alive(environ: Any, name: str) -> bool | None:
    """Whether the job still runs; None when the user manager did not say."""
    try:
        said = _systemd(environ, "systemctl", "--user", "is-active", name).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None
    if said in ("inactive", "failed", "unknown"):
        return False
    return True if said else None


def result_of(kept: Path, started_at: str) -> dict[str, Any]:
    """The result of this very batch: a folder of another board's batch of the same number says nothing."""
    found = _read(kept / "result.json")
    return found if found.get("started_at") == started_at else {}


def watch(listener: Any, conn: Any, batch: dict[str, Any], environ: Any) -> str:
    """The batch that runs: record its result when it is there, or that its job is gone without one."""
    number, kept = batch["id"], folder(environ, listener.project, batch["id"])
    found = result_of(kept, batch["started_at"])
    if not found:
        not_started = _read(kept / "job.json").get("started_at") == batch["started_at"] and (kept / "not-started").exists()
        if not not_started and (batch["age"] < START_SECONDS or alive(environ, unit(listener.project, number)) is not False):
            if batch.get("long"):
                tell_long(listener, conn, batch, kept, environ)
            return ""
        found = result_of(kept, batch["started_at"])  # written just before it ended
    if not found:
        why = (kept / "not-started").read_text(encoding="utf-8", errors="replace") if not_started else ""
        found = {"complete": False, "log": str(kept / "logs"),
                 "note": f"its job did not start: {why}" if not_started else
                         "its job ended before it came to a result (killed, or the machine was restarted)"}
    record = "SELECT ticket_board.record_test_batch_run(%s, %s::jsonb)"
    try:  # as text, not as \u escapes: a database that is not UTF-8 refuses each of those
        ended = _value(conn.execute(record, (number, json.dumps(found, ensure_ascii=False))).fetchone())
    except Exception as exc:  # a result the board refuses is no result; a board that is away refuses this too
        found = {"complete": False, "log": str(kept / "logs"), "note": f"the board refused its result: {_first_line(exc)}"}
        ended = _value(conn.execute(record, (number, json.dumps(found, ensure_ascii=False))).fetchone())
    listener.logger.info("Test batch %s on %s: %s", number, batch["commit"][:12], ended)
    take_away(listener, number, environ)
    return str(ended)


def _span(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} s"
    return f"{seconds // 60} min" if seconds < 3600 else f"{seconds // 3600} h {seconds % 3600 // 60} min"


def tell_long(listener: Any, conn: Any, batch: dict[str, Any], kept: Path, environ: Any) -> None:
    """Give the board what the job of a batch that runs long is doing, for the Director's one notice."""
    now = _read(kept / "current.json")  # what the runner started last; nothing while it is still cloning
    log = str(now.get("log") or kept / "logs" / "job.log")
    try:
        quiet = _span(time.time() - os.stat(log).st_mtime)
    except OSError:
        quiet = "an unknown time"
    home = str(environ.get("HOME") or "").rstrip("/")
    about = {"age": _span(batch["age"]), "command": str(now.get("command") or "the clean clone"),
             "line": str(now.get("line") or "git")[:600], "log": log, "quiet": quiet,
             "short_log": "~" + log[len(home):] if home and log.startswith(home + "/") else log}
    told = _value(conn.execute("SELECT ticket_board.note_test_batch_long(%s, %s::jsonb)",
                               (batch["id"], json.dumps(about, ensure_ascii=False))).fetchone())
    if told is not None:
        listener.logger.info("Test batch %s runs long: %s, quiet for %s", batch["id"], about["command"], quiet)


def remove_old_logs(listener: Any, conn: Any, environ: Any) -> None:
    """Remove the folders of the batches the board no longer needs the logs of. A folder goes only when it is this program's
    own: a folder of this account, not a link, whose job file names this project and this very batch."""
    root = folder(environ, listener.project, 0).parent
    try:
        numbers = [int(name) for name in os.listdir(root)  # longer than the board's numbers go: not a batch's folder
                   if name.isascii() and name.isdigit() and len(name) <= 18 and str(int(name)) == name]
        if not numbers:
            return
        old = _value(conn.execute("SELECT ticket_board.test_batch_logs_old(%s::bigint[])", (numbers,)).fetchone()) or {}
        for number, started_at in old.items():
            kept = root / number
            job = _read(kept / "job.json")
            if (kept.is_symlink() or os.stat(kept).st_uid != os.geteuid() or job.get("project") != listener.project
                    or job.get("batch") != int(number) or job.get("started_at") != started_at):
                continue
            remove(kept)
            listener.logger.info("Test batch %s: its logs are removed", number)
    except Exception as exc:  # old logs stay; the batch that was started runs either way
        listener.logger.warning("Test batches: old logs not removed: %s", _first_line(exc))


def remove(folder_: Path) -> None:
    # A suite may leave folders nobody may write to.
    subprocess.run(["chmod", "-R", "u+rwX", "--", str(folder_)], stdin=subprocess.DEVNULL, capture_output=True)
    shutil.rmtree(folder_, ignore_errors=True)


def take_away(listener: Any, number: int, environ: Any) -> None:
    """Stop what is left of a batch's job and remove its clones. Its logs stay."""
    name = unit(listener.project, number)
    if alive(environ, name) is not False:
        _systemd(environ, "systemctl", "--user", "--no-block", "stop", name)
        if alive(environ, name) is not False:
            return  # the next pass asks again; its clones may still be in use
    work_folder = clones(environ, listener.project, number)
    if work_folder.exists():
        remove(work_folder)
