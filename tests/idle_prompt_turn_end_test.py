#!/usr/bin/env python3
"""SYRD-987: Claude's idle prompt keeps its turn's end at the Stop.

Claude's idle-prompt Notification hook writes idle again a minute or so after
a Stop, and its `updated_at` is the prompt's. The activity gate reads the
trusted idle write's time as the line between a turn's own children and a
finished turn's (SYRD-101), so the prompt moved that line past every process
the turn had left started in between -- a sweep's next process -- and a quiet
sweep read as stale leftovers (SYRD-984, Audit, 2026-12-05).

So the prompt's write carries `turn_ended_at`: the Stop's (or StopFailure's)
own time, or what an earlier prompt carried; any other write carries nothing.
Both writers of a pane's record -- the hook script panes run, and the store
the listener and its tests write through -- follow the one rule; this holds
them to it, the real script run as a pane runs it among them, and holds the
reader to honour the field only on the prompt that carried it.

SYRD-988 carries the turn's `background_work` on that prompt too; the two
writers are held together on it after every write as well (SYRD-992).
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ticket_board.notify_listener import PaneHookStateStore  # noqa: E402

HOOK = ROOT / "scripts" / "ticket-board-pane-idle-hook"
TARGET = "p987-audit:0.0"
PROMPT, STOP, FAILURE = "claude.Notification.idle_prompt", "claude.Stop", "claude.StopFailure"
START = "claude.UserPromptSubmit"
CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


#: name -> (writes, the step whose own time each step's turn_ended_at must be, or None for none).
SEQUENCES = {
    "a Stop, then its idle prompt, twice": (
        [("busy", START), ("idle", STOP), ("idle", PROMPT), ("idle", PROMPT)], [None, None, 1, 1]),
    "a quota's StopFailure, then the prompt": ([("busy", START), ("idle", FAILURE), ("idle", PROMPT)], [None, None, 1]),
    "a prompt with no turn end before it": ([("busy", START), ("idle", PROMPT), ("idle", PROMPT)], [None, None, None]),
    "a new turn ends the carry": (
        [("idle", STOP), ("idle", PROMPT), ("busy", START), ("idle", PROMPT)], [None, 0, None, None]),
    "a session start is no turn end": ([("idle", "claude.SessionStart"), ("idle", PROMPT)], [None, None]),
    "the next Stop is its own end": (
        [("idle", STOP), ("idle", PROMPT), ("busy", START), ("idle", STOP), ("idle", PROMPT)], [None, 0, None, None, 3]),
}


#: SYRD-992: name -> (writes as (state, source, the work a Stop says still runs or None), the work each write's record
#: carries after it, or None for none). Both writers alike, from a Stop with work.
WORK = {
    "A": {"pane_pid": 4100, "pane_start_time": 5000, "session_id": "s-a",
          "tasks": [{"id": "sweep", "type": "local_bash", "status": "running"}]},
    "B": {"pane_pid": 4100, "pane_start_time": 5000, "session_id": "s-a",
          "tasks": [{"id": "mutants", "type": "local_bash", "status": "running"}]},
}
WORK_SEQUENCES = {
    "a Stop with work, then its idle prompt, twice": (
        [("busy", START, None), ("idle", STOP, "A"), ("idle", PROMPT, None), ("idle", PROMPT, None)],
        [None, "A", "A", "A"]),
    "a Stop with work, its prompt, a Stop with nothing, its prompt": (
        [("idle", STOP, "A"), ("idle", PROMPT, None), ("idle", STOP, None), ("idle", PROMPT, None)],
        ["A", "A", None, None]),
    "a Stop with nothing right after a Stop with work": (
        [("idle", STOP, "A"), ("idle", STOP, None), ("idle", PROMPT, None)], ["A", None, None]),
    "a new turn ends the work's carry": (
        [("idle", STOP, "A"), ("idle", PROMPT, None), ("busy", START, None), ("idle", PROMPT, None)],
        ["A", "A", None, None]),
    "the next Stop's work is its own": (
        [("idle", STOP, "A"), ("idle", PROMPT, None), ("busy", START, None), ("idle", STOP, "B"),
         ("idle", PROMPT, None)], ["A", "A", None, "B", "B"]),
    "a quota's StopFailure with work, then the prompt": (
        [("busy", START, None), ("idle", FAILURE, "A"), ("idle", PROMPT, None)], [None, "A", "A"]),
    "a prompt with no turn end before it carries none": (
        [("busy", START, None), ("idle", PROMPT, None), ("idle", PROMPT, None)], [None, None, None]),
}


def load_hook():
    loader = importlib.machinery.SourceFileLoader("ticket_board_pane_idle_hook_987", str(HOOK))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def replay(write, read, writes) -> list:
    """Each write's turn_ended_at, said as the index of the write whose own time it is, or None."""
    times, said = [], []
    for state, source in writes:
        write(state, source)
        record = read()
        times.append(record["updated_at"])
        ended = record.get("turn_ended_at")
        said.append(None if ended is None else (times.index(ended) if ended in times else f"unknown {ended}"))
    return said


def main() -> int:
    hook = load_hook()
    with tempfile.TemporaryDirectory(prefix="syrd987.") as raw:
        tmp = Path(raw)
        for n, (name, (writes, expected)) in enumerate(SEQUENCES.items()):
            hook_dir, store_dir = tmp / f"hook{n}", tmp / f"store{n}"
            clock = [1_800_000_000.0]
            store = PaneHookStateStore(store_dir)

            def store_write(state: str, source: str) -> None:
                clock[0] += 61.0
                store.write(TARGET, state, source=source, now=clock[0])

            def hook_write(state: str, source: str) -> None:
                time.sleep(0.002)  # every write its own time
                hook._write_state(hook_dir, TARGET, state, source=source)

            def reader(directory: Path):
                return lambda: json.loads(next(directory.glob("*.json")).read_text(encoding="utf-8"))

            by_hook, by_store = replay(hook_write, reader(hook_dir), writes), replay(store_write, reader(store_dir), writes)
            check(by_hook == expected and by_store == expected,
                  f"{name}: the hook and the store carry the turn's end alike: hook {by_hook}, store {by_store}, "
                  f"expected {expected}")

        # SYRD-992: and the work the turn said was still running, after every write, alike.
        for n, (name, (writes, expected)) in enumerate(WORK_SEQUENCES.items()):
            hook_dir, store_dir = tmp / f"work-hook{n}", tmp / f"work-store{n}"
            clock = [1_800_000_000.0]
            store = PaneHookStateStore(store_dir)

            def carried(directory: Path) -> object:
                record = json.loads(next(directory.glob("*.json")).read_text(encoding="utf-8"))
                if "background_work" not in record:
                    return None
                return next((label for label, work in WORK.items() if record["background_work"] == work),
                            f"unknown {record['background_work']}")

            by_hook, by_store = [], []
            for state, source, work in writes:
                time.sleep(0.002)
                hook._write_state(hook_dir, TARGET, state, source=source,
                                  background_work=WORK[work] if work else None)
                by_hook.append(carried(hook_dir))
                clock[0] += 61.0
                store.write(TARGET, state, source=source, now=clock[0])
                if work:  # the store takes no work of its own: the Stop's record as the hook script writes it
                    path = next(store_dir.glob("*.json"))
                    record = json.loads(path.read_text(encoding="utf-8"))
                    path.write_text(json.dumps({**record, "background_work": WORK[work]}), encoding="utf-8")
                by_store.append(carried(store_dir))
            check(by_hook == expected and by_store == expected,
                  f"{name}: the hook and the store carry the turn's work alike after every write: hook {by_hook}, "
                  f"store {by_store}, expected {expected}")

        # A turn end later than the prompt's own write -- a clock stepped back between them -- is not kept: the line
        # never moves past the time the record says it was written.
        future = tmp / "future"
        store = PaneHookStateStore(future)
        store.write(TARGET, "idle", source=STOP, now=1_800_000_300.0)
        store.write(TARGET, "idle", source=PROMPT, now=1_800_000_200.0)
        stepped = json.loads(next(future.glob("*.json")).read_text(encoding="utf-8"))
        check("turn_ended_at" not in stepped, f"the store keeps no turn end later than its write: {stepped}")
        (future / "p987-audit_0.0.json").write_text(json.dumps(
            {"target": TARGET, "state": "idle", "source": STOP, "updated_at": time.time() + 3600.0}))
        hook._write_state(future, TARGET, "idle", source=PROMPT)
        stepped = json.loads(next(future.glob("*.json")).read_text(encoding="utf-8"))
        check("turn_ended_at" not in stepped, f"nor does the hook script: {stepped}")

        # The real script, as a pane's Claude runs it: Stop, then the idle prompt a moment later.
        state_dir, session_dir, home = tmp / "live-state", tmp / "live-session", tmp / "home"
        home.mkdir()
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "LANG": "C.UTF-8"}
        for state, source in (("busy", START), ("idle", STOP), ("idle", PROMPT)):
            time.sleep(0.05)
            done = subprocess.run([sys.executable, str(HOOK), state, "--source", source, "--target", TARGET,
                                   "--state-dir", str(state_dir), "--session-dir", str(session_dir)],
                                  input="{}", capture_output=True, text=True, timeout=60, cwd=tmp, env=env)
            check(done.returncode == 0, f"the hook runs for {source}: {done.returncode} {done.stderr[-400:]}")
            if source == STOP:
                stopped = json.loads(next(state_dir.glob("*.json")).read_text(encoding="utf-8"))["updated_at"]
        record = json.loads(next(state_dir.glob("*.json")).read_text(encoding="utf-8"))
        check(record["source"] == PROMPT and record["turn_ended_at"] == stopped < record["updated_at"],
              f"the installed hook's idle prompt keeps the Stop's time as its turn's end: {record}")
        read = PaneHookStateStore(state_dir).read(TARGET)
        check(read is not None and read.turn_ended_at == stopped and read.updated_at == record["updated_at"],
              f"and the listener reads it so: {read}")

        # Honoured only on the idle prompt that carried it: a stray field on any other record is nothing.
        stray = tmp / "stray"
        stray.mkdir()
        for source in (STOP, "claude.SessionStart", "listener.stale_codex_busy_recovery"):
            (stray / "p987-audit_0.0.json").write_text(json.dumps(
                {"target": TARGET, "state": "idle", "source": source, "updated_at": 200.0, "turn_ended_at": 100.0}))
            got = PaneHookStateStore(stray).read(TARGET)
            check(got is not None and got.turn_ended_at is None, f"a {source} record's turn_ended_at is not read: {got}")
        (stray / "p987-audit_0.0.json").write_text(json.dumps(
            {"target": TARGET, "state": "busy", "source": PROMPT, "updated_at": 200.0, "turn_ended_at": 100.0}))
        got = PaneHookStateStore(stray).read(TARGET)
        check(got is not None and got.turn_ended_at is None, f"nor a busy record's: {got}")
        for bad in ("100", True, None, [1]):
            (stray / "p987-audit_0.0.json").write_text(json.dumps(
                {"target": TARGET, "state": "idle", "source": PROMPT, "updated_at": 200.0, "turn_ended_at": bad}))
            got = PaneHookStateStore(stray).read(TARGET)
            check(got is not None and got.turn_ended_at is None and got.updated_at == 200.0,
                  f"an unreadable turn_ended_at {bad!r} reads as none, the record as before: {got}")

    print(f"idle_prompt_turn_end_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
