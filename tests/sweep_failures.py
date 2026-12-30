"""What a red suite failed with: its last line, and whether only the live boundary's drift report made it red.

Part of `tests/sweep.py`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
import typing
from datetime import datetime, timezone

if typing.TYPE_CHECKING:
    from sweep import Result

_ABS_PATH_RE = re.compile(r"(?:(?<=^)|(?<=[\s'\"(\[{=:,]))/[^\s'\"()\[\]{},:;]+")
# What differs from one run to the next of the very same failure (SYRD-1107): an id, a time, a duration, and numbers.
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\b")
_TIME_RE = re.compile(r"\b\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z\b|[+-]\d\d(?::?\d\d)?)?")
_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?(?=(?:ms|s)\b)")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{7,}\b")  # after the numbers: a long process id is one of those, not a hash
# A suite that prints only the end of what was said (`said[-600:]`) can start partway through a throwaway name. That
# partial first part says nothing. It is taken out only where a message can begin: a wider rule would also forget
# quoted words that tell two failures apart.
_START = r"""^(?:[\w.]*(?:Error|Exception): )?(?:FAILED CHECK: )?"""
# A relative path, up to its first `/`: at the start (in a tuple or quotes too), or after a label when it still shows a
# temporary tree. A path into the checkout is not a cut one, so its first folder still counts.
_CUT_PATH_RE = re.compile(rf"""((?:{_START}(?:\((?:-?\d+, )?)?['"]?)|(?<=: )(?=[^\s'"]*(?:/tmp/|\.[a-z0-9_]{{8}}/)))"""
                          r"""(?!(?:\.github|config|deploy|docker|docs|examples|scripts|skills|tests|ticket-board-ts)/)"""
                          r"""[\w.-]+(/[^\s'"()\[\]{},:;<>\\]*)""")
# The last name of a path, cut: a word at the very start with a closing quote and no opening one.
_CUT_NAME_RE = re.compile(rf"""({_START})[\w.-]+(?=\\?['"](?![A-Za-z]))""")
_MADE_NAME_RE = re.compile(r"\.[a-z0-9_]{8}(?=/|$)")  # what `mkdtemp` appends


def _without_cut_names(line: str) -> str:
    line = _CUT_PATH_RE.sub(lambda m: m[1] + "<cut>" + _MADE_NAME_RE.sub(".<made>", m[2]), line)
    return _CUT_NAME_RE.sub(r"\1<cut>", line)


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
            if raw.startswith("  namespace command:"):
                break  # the guard prints these last, on its way out, and one command may be many lines
            if raw.startswith("  ") or not stripped:
                continue
            in_drift = False
        if not stripped or stripped.startswith(f"# {result.plan.suite}:") or stripped.startswith("# retried alone"):
            continue
        kept.append(stripped)
    return kept, had_drift


_FAILURE_MARKER_RE = re.compile(r"\b(?:Traceback|AssertionError|FAILED)\b")


def _privileged_child_ran(stem: str, line: str) -> bool:
    return bool(re.match(rf"^{re.escape(stem)}:\s+privileged child ran\s+\d+\s+(?:checks?|tests?|cases?)\s*$", line))


def _suite_ok_line(stem: str, line: str, lines: list[str]) -> bool:
    """Whether `line` is a suite's own passing summary line."""
    prefix = rf"^{re.escape(stem)}:\s+"
    if re.match(prefix + r"\d+\s+unprivileged\s+(?:checks?|tests?|cases?)\s+ok(?:\s*\([^)]*\))?\s*$", line):
        return any(_privileged_child_ran(stem, prior) for prior in lines)
    return bool(
        re.match(prefix + r"(?:ok|\d+\s+(?:checks?|tests?|cases?)"
                          r"(?:\s+plus\s+the\s+privileged\s+case)?\s+ok)(?:\s*\([^)]*\))?\s*$", line)
        or _privileged_child_ran(stem, line)
        or re.match(r"^(?:desktop policy ownership|declarative launcher):\s+.*\bpassed\s*$", line)
    )


def _is_drift_only(result: Result) -> bool:
    """True when the suite's own checks printed an ok line and only `LIVE DRIFT` made it exit non-zero."""
    if result.status != "FAIL":
        return False
    lines, had_drift = _log_without_drift(result)
    if not had_drift or not lines:
        return False
    if any(_FAILURE_MARKER_RE.search(line) for line in lines):
        return False
    stem = Path(result.plan.suite).stem
    trailing = re.compile(rf"^(?:{re.escape(stem)}:\s+.*\bNOT RUN\b|(?:tenant_paths|team-launcher):)")
    while len(lines) > 1 and trailing.match(lines[-1]):
        lines.pop()
    return _suite_ok_line(stem, lines[-1], lines)


def _failure_line(result: Result) -> str:
    """Last meaningful output line excluding any `LIVE DRIFT` block, or 'TIMEOUT'."""
    if result.status == "TIMEOUT":
        return "TIMEOUT"
    lines, _had_drift = _log_without_drift(result)
    return lines[-1] if lines else ""


def _signal_name(number: int) -> str:
    try:
        return signal.Signals(number).name
    except ValueError:
        return f"signal {number}"


def describe_exit(returncode: int) -> str:
    """How a suite's process ended, in words (SYRD-1313): the signal that killed it by name, or its exit code. A sandbox
    or a shell passes a signal on as 128+n, so that status names the signal too."""
    if returncode < 0:
        return f"killed by {_signal_name(-returncode)}"
    if 128 < returncode <= 128 + 64:
        number = returncode - 128
        return f"exit {returncode}: {_signal_name(number)} (128+{number}, as a sandbox or shell passes a signal on)"
    return f"exit {returncode}"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def stop_after_timeout(proc: subprocess.Popen) -> str:
    """Stop a suite that ran past its timeout: SIGTERM, then SIGKILL if it does not go. Says which one ended it."""
    try:
        proc.terminate()
        proc.wait(timeout=5)
        return "SIGTERM"
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait(timeout=5)
        return "SIGKILL"


def end_log(log: Path, suite: str, clock: float, ending: str) -> None:
    """Append the log's last line: when the suite ended, how long it ran, and how it ended (SYRD-1313). A log whose last
    output has no newline gets one first, so that the line is its own and the suite's words stay its words."""
    with log.open("rb") as raw:
        raw.seek(0, os.SEEK_END)
        size = raw.tell()
        raw.seek(max(size - 1, 0))
        last = raw.read(1)
    cut = size > 0 and last != b"\n"
    with log.open("a", encoding="utf-8") as out:
        out.write(("\n" if cut else "")
                  + f"# {suite}: ended {now()} after {time.monotonic() - clock:.0f}s: {ending}\n")


# The last line a sweep writes to a suite's log: `# <suite>: ended <UTC time> after <n>s: <how it ended>`.
_ENDED_RE = re.compile(r"^# (?P<suite>.+?): ended \S+ after \d+s: (?P<how>.*)$")


def ending_of(result: Result) -> str:
    """How the suite's process ended: the sweep's own record of it (SYRD-1313), or for a result read back from a saved
    log, the last `ended` line of that log. "" when neither has one."""
    if getattr(result, "ending", ""):
        return result.ending
    try:
        lines = result.log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for raw in reversed(lines):
        found = _ENDED_RE.match(raw)
        if found and found["suite"] == result.plan.suite:
            return found["how"]
    return ""


def folders_header(suite: str, *folders: Path) -> str:
    """The log line naming the folders this run used, which its failure may quote; a saved base log keeps it."""
    return f"# {suite}: folders {json.dumps([str(folder) for folder in folders])}\n"


def _run_folders(result: Result) -> list[str]:
    start = f"# {result.plan.suite}: folders "
    try:
        with result.log.open(encoding="utf-8", errors="replace") as log:
            log.readline()
            line = log.readline()
        return json.loads(line[len(start):]) if line.startswith(start) else []
    except (OSError, ValueError):
        return []


def _normalize_failure_line(line: str, folders: typing.Sequence[str] = ()) -> str:
    """Normalize a failure line by stripping the run's folders, absolute paths, ids, times and numbers."""
    for folder in folders:
        # Wherever it stands (after `">`, after a `\n` in a repr), with the throwaway names beneath it.
        line = re.sub(re.escape(folder) + r"(?![\w-]|\.[\w-])(?:/[^\s'\"()\[\]{},:;<>\\]*)?", "<path>", line)
    text = _ABS_PATH_RE.sub("<path>", _without_cut_names(line))
    for pattern, stands_for in ((_UUID_RE, "<id>"), (_TIME_RE, "<time>"), (_DURATION_RE, "<num>"),
                                (_NUM_RE, "<num>"), (_HEX_RE, "<num>")):
        text = pattern.sub(stands_for, text)
    return " ".join(text.split())


def _normalized_failure(result: Result) -> str:
    return _normalize_failure_line(_failure_line(result), _run_folders(result))


def _same_failure(one: Result, other: Result) -> bool:
    return (one.status == "TIMEOUT") == (other.status == "TIMEOUT") \
        and _normalized_failure(one) == _normalized_failure(other)


def write_report(path: Path, results: list[Result], comparison: typing.Any, could_not_run: dict[str, list[str]],
                 blamed: dict[str, str], excluded: list[str] = ()) -> None:
    """What came of each suite, for a test batch (SYRD-1230): how many passed, each that did not simply pass in the
    words of `scripts/test_batch_runner.py`, by requirement those that could not run here, and those the sweep never takes."""
    suites: dict[str, dict] = {}

    def add(result: Result, said: str, why: str) -> None:
        stem = Path(result.plan.suite).stem
        culprit = blamed.get(result.plan.suite, "").split(" ")[0]
        suites[stem] = {"suite": stem, "result": said, "why": why, "ended": ending_of(result), "log": str(result.log),
                        "blamed": culprit if re.fullmatch(r"[0-9a-f]{7,40}", culprit) else ""}

    of = {} if comparison is None else {name: label for label, names in comparison.verdicts.items() for name in names}
    drifted = () if comparison is None else comparison.drift_only
    skipped = {name for names in could_not_run.values() for name in names}
    for result in results:
        stem = Path(result.plan.suite).stem
        if stem in skipped or result.status == "PASS":
            continue
        if result.status == "PASS-ON-RETRY":
            add(result, "noise", "declared load-sensitive: red beside the others, passed alone")
        elif stem in drifted or _is_drift_only(result):
            add(result, "noise", "its checks passed; live files changed under it")
        elif of.get(stem) == "passed on rerun":
            add(result, "by_chance", (_failure_line(result) or ending_of(result))[:300])
        else:
            # A suite that printed nothing is said by how it ended, not by an empty line (SYRD-1313).
            add(result, "failed", (of.get(stem, "red") + ": " + (_failure_line(result) or ending_of(result)))[:300])
    passed = sum(result.status == "PASS" for result in results)
    path.write_text(json.dumps({"passed": passed, "suites": list(suites.values()), "could_not_run": could_not_run,
                                "excluded": list(excluded)}, indent=1), encoding="utf-8")


def print_summary(*, results: list, excluded: list[tuple[str, str]], out: Path, jobs: int, elapsed: float,
                  commit: str | None, tree: str | None, dirty: bool, base_commit: str | None,
                  verdicts: dict[str, list[str]] | None, verdicts_order: tuple[str, ...],
                  different_failures: dict[str, tuple[str, str]] | None = None,
                  drift_only: list[str] | None = None,
                  could_not_run: dict[str, list[str]] | None = None, not_run: int = 0,
                  reused_base: int = 0, reused_earlier: int = 0, waited: float = 0.0) -> None:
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
        total_red = sum(len(names) for names in verdicts.values()) + len(drifted) + total_unrunnable - not_run
        headline = ", ".join(f"{len(verdicts[label])} {label}" for label in verdicts_order)
        if drifted:
            headline += f", {len(drifted)} drift only"
        if total_unrunnable:
            headline += f", {total_unrunnable} could not run here"
        print(f"sweep: against {base_commit[:12]} ({total_red} red): {headline}")
        diffs = different_failures or {}
        for label in verdicts_order:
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
        earlier = f" ({reused_earlier} measured on an earlier commit of the base)" if reused_earlier else ""
        print(f"sweep: reused {reused_base} base result{'s' if reused_base != 1 else ''}{earlier}")
    if waited >= 1:
        print(f"sweep: waited {waited:.0f}s for its turn before starting")
