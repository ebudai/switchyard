"""`switchyard-bounded`: run one command under a deadline, as a role's tool would (SYRD-616).

SYRD-403's `tests/bounded_run.py` bounds the board's own mutation and
adversarial runs. This is the same discipline for any command a role starts:
a test, a mutation plan, a comparison.

* `--deadline DUR` is a hard deadline. At it the command's own process group,
  and every descendant that left it, is sent SIGINT, then SIGTERM, then
  SIGKILL, `--grace` apart. Whatever outlives that is reported, never waited
  for. A timeout exits 124, never 0.
* `--expect DUR` declares a longer budget than the board's observation
  threshold, so the Director is not told about a quiet long test too early.
  Nothing is stopped at it.
* `--run NAME --total DUR` shares one whole-run deadline between every command
  of a run: each gets no more than the run has left, and once it is spent the
  next command is refused (124) without starting.
* `--mutants N --clean DUR [--factor F]` is `--expect` for a mutation plan,
  scaled to it (SYRD-882): N mutants, each up to F (10) times the measured
  clean run and at least 60s, as SYRD-845 bounds one case. Nothing is stopped
  at it; the board hears only of a plan that outlives its own hang bound.
* `--ticket ID` names the open ticket the command is for, so the board files
  the lease under it even outside a ticket's worktree or when a role holds
  several tickets at once (SYRD-1234).
* The declaration is written beside the pane-state files for the listener
  (`execution_lease.declare`) and withdrawn when the command ends.
* SIGINT, SIGTERM or SIGHUP sent to this wrapper -- a person, or the
  Director's interrupt carried out by the listener -- stops the command's
  group the same way and exits 130, saying who asked when the board left a
  marker.

An output the caller redirected -- to a file or a pipe, as a role's tool
does -- is the command's own (SYRD-926): the command writes there directly,
byte for byte, unlimited, while it runs. Before, every output was cut to
64 KiB, head and tail, and decoded as UTF-8 with replacement, so a tar
redirected to a file arrived cut and altered, and the run still exited 0.
An output that is a terminal goes to a file, not a pipe, as in SYRD-403: a
child that never reads its input cannot block it, and nothing left behind can
hold its output open. At most `--output-limit` bytes of it (1 MiB) are printed,
head and tail, as the bytes the command wrote, never decoded. `--output-limit`
given explicitly bounds both outputs, redirected or not. Wherever an output is
cut, a line on stderr names it and the bytes omitted, and a command that exited
0 exits 123 instead (125 when processes were also left over; the verdict names
both). When the command elevates (pkexec, sudo), redirect to a file, not a
pipe: a descendant running as another user may be beyond the wrapper's signals
and outlive it, and it holds a pipe's reader open, while a file never waits.
The command's stdin is /dev/null.
A wrapper killed outright can stop nothing, so the kernel does: the command
inherits the read end of a pipe only the wrapper writes to, and that end is
set to send SIGKILL to the command's group when the writer goes (SYRD-1270).
Before, the command ran on with no deadline. A descendant that left the group
is not reached this way, nor is any once the command and its children have all
closed that descriptor.
The command runs in a process group of its own inside the caller's session,
so the board sees one session for one tool command, and nothing outside that
group -- the provider, the caller's shell, another role -- is ever signalled.
The wrapper adopts the orphans its command leaves (it is their subreaper) and
reaps each one that exits while the command runs. Before SYRD-840 it reaped
them only at the end, so a 40-minute run left exited git children waiting as
zombies under the pane, and the board kept a lease open for each and alerted
on it.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import os
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from . import execution_lease as lease

DEFAULT_GRACE_SECONDS = 5.0
#: Rolling soft-lease window renewed while `--wait` runs without a hard deadline (SYRD-1274).
WAIT_LEASE_SECONDS = 1800.0
DEFAULT_OUTPUT_LIMIT = 1024 * 1024  # a terminal's; an output the caller redirected is never cut (SYRD-926)
EXIT_TRUNCATED = 123
EXIT_TIMEOUT = 124
EXIT_LEFTOVER = 125
EXIT_INTERRUPTED = 130
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGKILL)
PR_SET_CHILD_SUBREAPER = 36
LIFELINE_FD_FLOOR = 100  # out of the way of the descriptors a shell script opens by number


@dataclass
class Output:
    """What is printed of one of the command's outputs: all of it, or its head and tail around a marker. Bytes, never
    decoded."""
    data: bytes
    size: int
    limit: int
    omitted: int = 0


@dataclass
class Result:
    status: str  # completed | timeout | interrupted | refused
    returncode: int | None
    seconds: float
    reason: str = ""
    signals: list[str] = field(default_factory=list)
    leftover: list[int] = field(default_factory=list)
    stdout: Output | None = None  # None: passed straight through to the caller's own
    stderr: Output | None = None

    @property
    def cut(self) -> list[tuple[str, Output]]:
        """Each output that was cut, by name."""
        return [(name, output) for name, output in (("stdout", self.stdout), ("stderr", self.stderr))
                if output is not None and output.omitted]

    @property
    def exit_code(self) -> int:
        if self.status == "completed":
            if self.returncode == 0 and self.leftover:
                return EXIT_LEFTOVER
            if self.returncode == 0 and self.cut:
                return EXIT_TRUNCATED
            return int(self.returncode or 0)
        return EXIT_INTERRUPTED if self.status == "interrupted" else EXIT_TIMEOUT


def _subreaper() -> bool:
    try:
        import ctypes

        return ctypes.CDLL(None, use_errno=True).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False


def _own_children() -> set[int]:
    children: set[int] = set()
    for entry in Path(f"/proc/{os.getpid()}/task").glob("*/children"):
        try:
            children |= {int(pid) for pid in entry.read_text().split()}
        except OSError:
            continue
    return children


def _alive(pid: int) -> bool:
    """Running, not a zombie waiting for its reaper."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return stat[stat.rfind(")") + 2:].split()[:1] != ["Z"]


def _group_members(pgid: int) -> set[int]:
    members: set[int] = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            fields = stat[stat.rfind(")") + 2:].split()
        except (OSError, IndexError):
            continue
        if len(fields) > 2 and fields[2] == str(pgid) and fields[0] != "Z":
            members.add(int(entry.name))
    return members


def _reap(pids: set[int]) -> None:
    for pid in pids:
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass


def _read_bounded(handle, limit: int) -> Output:
    size = os.fstat(handle.fileno()).st_size
    handle.seek(0)
    if size <= limit:
        return Output(handle.read(size), size, limit)
    half = limit // 2
    head = handle.read(half)
    handle.seek(size - half)
    tail = handle.read(half)
    omitted = size - 2 * half
    return Output(head + f"\n[... {omitted} bytes omitted ...]\n".encode() + tail, size, limit, omitted)


def _captured(limit: int | None):
    """A file for an output that is bounded; nothing for one passed straight through."""
    return tempfile.TemporaryFile() if limit is not None else contextlib.nullcontext(None)


def _lifeline() -> tuple[int, int]:
    """(the read end the command inherits, the write end this process keeps and never writes to)."""
    read_end, write_end = os.pipe()
    try:
        return fcntl.fcntl(read_end, fcntl.F_DUPFD_CLOEXEC, LIFELINE_FD_FLOOR), write_end
    except OSError:  # a descriptor limit under the floor: the low number does as well
        return os.dup(read_end), write_end
    finally:
        os.close(read_end)


def _arm(read_end: int, pgid: int) -> None:
    """Have the kernel send SIGKILL to the group `pgid` when the pipe's last writer is gone."""
    fcntl.fcntl(read_end, fcntl.F_SETOWN, -pgid)
    fcntl.fcntl(read_end, fcntl.F_SETSIG, signal.SIGKILL)
    fcntl.fcntl(read_end, fcntl.F_SETFL, fcntl.fcntl(read_end, fcntl.F_GETFL) | os.O_ASYNC)


def stop(pgid: int, gained, *, grace: float) -> tuple[list[str], list[int]]:
    """SIGINT, SIGTERM, SIGKILL to the group and to each gained descendant, `grace` apart; what was sent, what is left.

    `gained` is called again at each step, so a descendant that leaves the
    group or is reparented here mid-way is stopped too.
    """
    sent: list[str] = []
    for index, sig in enumerate(STOP_SIGNALS):
        targets = gained()
        if not _group_members(pgid) and not targets:
            break
        sent.append(signal.Signals(sig).name)
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        for pid in targets:
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        until = time.monotonic() + grace
        while time.monotonic() < until:
            _reap(gained() | {pgid})
            if not _group_members(pgid) and not {pid for pid in gained() if _alive(pid)}:
                break
            time.sleep(0.02)
    _reap(gained() | {pgid})
    left = sorted(_group_members(pgid) | {pid for pid in gained() if _alive(pid)})
    return sent, left


def _run_budget(directory: Path, name: str, total: float, now: float) -> float:
    """Seconds the run named `name` has left, starting it on first use."""
    path = directory / f"run-{name}.json"
    record = lease._read_json(path)
    if record is None or float(record.get("total") or 0) != float(total):
        record = {"started": now, "total": float(total)}
        lease._write_json(path, record)
    return float(record["started"]) + float(record["total"]) - now


def run(argv: Sequence[str], *, deadline: float | None = None, expect: float | None = None, grace: float = DEFAULT_GRACE_SECONDS,
        stdout_limit: int | None = DEFAULT_OUTPUT_LIMIT, stderr_limit: int | None = DEFAULT_OUTPUT_LIMIT,
        label: str = "", run_name: str = "", total: float | None = None, ticket: str = "", wait: bool = False,
        directory: Path | None = None, cwd: str | None = None) -> Result:
    """Run `argv` under its deadline; see the module docstring.

    An output whose limit is None is this process's own, which the command inherits and writes to directly."""
    started, wall = time.monotonic(), time.time()
    directory = lease.lease_dir() if directory is None else directory
    limit = deadline
    if run_name and total is not None:
        left = _run_budget(directory, run_name, total, wall)
        if left <= 0:
            return Result("refused", None, 0.0, f"the run {run_name!r} has spent its whole-run budget of {total:g}s")
        limit = left if limit is None else min(limit, left)
    hard = limit is not None
    own = lease.SessionLease(directory)
    sweep = _subreaper()
    before = _own_children()
    requested: list[int] = []

    def ask_to_stop(signum, _frame) -> None:
        requested.append(signum)

    previous = {sig: signal.signal(sig, ask_to_stop) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    with _captured(stdout_limit) as out, _captured(stderr_limit) as err:
        lifeline, held = _lifeline()
        try:
            proc = subprocess.Popen(list(argv), cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=err, process_group=0,
                                    pass_fds=(lifeline,))
            try:
                _arm(lifeline, proc.pid)
            except OSError as exc:
                print(f"switchyard-bounded: the command would outlive a killed wrapper ({exc})", file=sys.stderr)
        except BaseException:
            os.close(held)
            raise
        finally:
            os.close(lifeline)
        budget = limit if hard else (expect if expect is not None else (WAIT_LEASE_SECONDS if wait else None))
        cmd_summary = lease.sanitize_command(argv, cwd=cwd or os.getcwd())
        renew_at = started + WAIT_LEASE_SECONDS / 3 if (wait and not hard and expect is None) else None
        if budget is not None:
            try:
                own.declare(budget, hard=hard, label=label, now=wall,
                            command=cmd_summary, run=run_name, ticket=ticket, wait=wait)
            except OSError as exc:
                print(f"switchyard-bounded: the board will not see this budget ({exc})", file=sys.stderr)

        def gained() -> set[int]:
            return (_own_children() - before - {proc.pid}) if sweep else set()

        status, reason = "completed", ""
        try:
            while proc.poll() is None:
                if requested:
                    status = "interrupted"
                    break
                if hard and time.monotonic() - started >= limit:
                    status, reason = "timeout", f"no result within {limit:g}s"
                    break
                if renew_at is not None and time.monotonic() >= renew_at:
                    with contextlib.suppress(OSError):
                        own.declare(WAIT_LEASE_SECONDS, hard=False, label=label, command=cmd_summary,
                                    run=run_name, ticket=ticket, wait=True)
                    renew_at = time.monotonic() + WAIT_LEASE_SECONDS / 3
                _reap(gained())  # an adopted orphan that exited is reaped now, not left a zombie under the pane (SYRD-840)
                time.sleep(0.05)
        finally:
            sent, left = (stop(proc.pid, gained, grace=grace) if status != "completed" or _group_members(proc.pid)
                          or gained() else ([], []))
            proc.poll()
            os.close(held)  # only now: the command's group has been stopped, or never outlived the command
            own.withdraw()
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        if status == "interrupted":
            marker = own.interrupt_marker()
            reason = (f"interrupted by the {marker.get('actor') or 'Director'}: {marker.get('reason') or 'no reason given'}"
                      if marker else f"interrupted by {signal.Signals(requested[0]).name}")
        if sent:
            reason = (reason + "; " if reason else "") + f"process group {proc.pid} sent {', '.join(sent)}"
        if left:
            reason = (reason + "; " if reason else "") + f"still present after cleanup: {left}"
        return Result(status, proc.returncode if status == "completed" else None, round(time.monotonic() - started, 3),
                      reason, sent, left, None if out is None else _read_bounded(out, stdout_limit),
                      None if err is None else _read_bounded(err, stderr_limit))


def _byte_count(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError(f"{text} is not a byte count")
    return value


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="switchyard-bounded",
        description="Run one command under a deadline the board can see. A timeout exits 124, never 0.")
    parser.add_argument("--deadline", type=lease.parse_duration, help="hard deadline: stop the command at it (e.g. 20m)")
    parser.add_argument("--expect", type=lease.parse_duration, help="expected budget: tell the board, stop nothing")
    parser.add_argument("--run", default="", help="a name shared by every command of one run")
    parser.add_argument("--total", type=lease.parse_duration, help="the run's whole-run deadline (with --run)")
    parser.add_argument("--grace", type=float, default=DEFAULT_GRACE_SECONDS, help="seconds between stop signals")
    parser.add_argument("--output-limit", type=_byte_count, default=None,
                        help=f"bytes of each output kept, head and tail (default: {DEFAULT_OUTPUT_LIMIT} for an output "
                             f"that is a terminal; a redirected output is passed through whole)")
    parser.add_argument("--mutants", type=int, help="a mutation plan of this many mutants: declare its scaled budget")
    parser.add_argument("--clean", type=lease.parse_duration, help="the plan's measured clean run (with --mutants)")
    parser.add_argument("--factor", type=float, default=10.0, help="each mutant's bound, times the clean run (default 10)")
    parser.add_argument("--label", default="", help="what this run is, for the board")
    parser.add_argument("--ticket", default="", help="the ticket this run is for, for the board")
    parser.add_argument("--wait", action="store_true",
                        help="mark this command as waiting for a project queue: does not count as running or test time")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("give the command after --")
    if (args.mutants is None) != (args.clean is None):
        parser.error("--mutants and --clean go together")
    if args.mutants is not None:
        if args.expect is not None:
            parser.error("give --expect or --mutants with --clean, not both")
        args.expect = lease.plan_budget(args.mutants, args.clean, factor=args.factor)
        honoured, cap = lease.capped(args.expect)
        print(f"switchyard-bounded: {args.mutants} mutants at up to max(60s, {args.factor:g} x {args.clean:g}s) each: "
              f"expecting {args.expect:g}s" + (f", capped at the board's {cap:g}s" if honoured < args.expect else ""),
              file=sys.stderr)
    if args.deadline is None and args.expect is None and args.total is None and not args.wait:
        parser.error("give --deadline, --expect, --wait, --mutants with --clean, or --run with --total")
    if (args.total is None) != (not args.run):
        parser.error("--run and --total go together")

    def limit(fd: int) -> int | None:
        # A redirected output protects the pane's context already, so it is never cut unless the caller asked.
        if args.output_limit is not None:
            return args.output_limit
        return DEFAULT_OUTPUT_LIMIT if os.isatty(fd) else None

    result = run(command, deadline=args.deadline, expect=args.expect, grace=args.grace, stdout_limit=limit(1),
                 stderr_limit=limit(2), label=args.label, run_name=args.run, total=args.total, ticket=args.ticket,
                 wait=args.wait)
    for output, stream in ((result.stdout, sys.stdout), (result.stderr, sys.stderr)):
        if output is not None:
            stream.flush()
            stream.buffer.write(output.data)
            stream.buffer.flush()
    for name, output in result.cut:
        print(f"switchyard-bounded: {name} was cut: {output.omitted} of its {output.size} bytes omitted from the middle, "
              f"at the output limit of {output.limit} bytes"
              + ("" if args.output_limit is not None else f"; redirect {name} to keep all of it"), file=sys.stderr)
    verdict = {"completed": f"exit {result.returncode}", "timeout": "timeout", "interrupted": "interrupted",
               "refused": "not started"}[result.status]
    # Exit 0 becomes the more serious of what went wrong around it: processes left over (125), then a cut (123).
    # Either way the verdict names everything that did (SYRD-938).
    why = (["processes were left over"] if result.leftover else []) + (["output was cut"] if result.cut else [])
    if result.status == "completed" and result.returncode == 0 and why:
        why_said = f"; {' and '.join(why)}, so this exits {result.exit_code}"
    else:
        why_said = "; output was cut" if result.cut else ""
    print(f"switchyard-bounded: {verdict} after {result.seconds:g}s" + (f"; {result.reason}" if result.reason else "")
          + why_said, file=sys.stderr)
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
