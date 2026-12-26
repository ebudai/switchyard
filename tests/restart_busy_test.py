#!/usr/bin/env python3
"""SYRD-1128: what `scripts/restart_busy.py` decides between two looks at a pane.

restart_role_idle_pane_live_test runs the whole rule on real panes. Here the pane changes while it is being looked at,
which a real one does only by chance:

* a hook that speaks during the look at the screen refuses the restart: a turn has begun;
* a command that ends between the two looks at the processes does not refuse it, and one that is still there does;
* a pid that another command took over in between is not "still running";
* a screen that cannot be read refuses it, with an idle record too, unless the pane has ended;
* Codex's status row is known by its shape, whatever it says and however long it has run;
* the age of a record is said in a unit a reader can use.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

from scripts import restart_busy  # noqa: E402
from scripts.ticket_board import turn_screen  # noqa: E402
from scripts.ticket_board.notify_listener import PaneActivityGate, PaneHookStateStore  # noqa: E402

CHECKS = 0
TARGET, NOW = "p1128-app:0.0", 1_798_200_000.0
READY = json.loads((ROOT / "tests/fixtures/syrd1128_agy_interrupt.json").read_text())["screens"]["ready"]


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def gate_on(directory: Path, during_look=lambda: None) -> PaneActivityGate:
    """The real gate on a pane that shows agy's idle prompt; `during_look` runs as its screen is captured."""
    def tmux(argv, **_kw):
        if "capture-pane" in argv:
            during_look()
            return SimpleNamespace(stdout="\n".join(READY["rows"]) + "\n", returncode=0)
        if "#{pane_pid}" in argv:
            return SimpleNamespace(stdout="4100\n", returncode=0)
        extra = " 45" if "pane_height" in argv[-1] else ""
        return SimpleNamespace(stdout=f"{READY['cursor'][0]} {READY['cursor'][1]}{extra}\n", returncode=0)
    gate = PaneActivityGate(state_store=PaneHookStateStore(directory), cursor_position_runner=tmux, capture_pane_runner=tmux,
                            pane_pid_runner=tmux, wall_time=lambda: NOW, sleeper=lambda _seconds: None,
                            role_runtimes={"app": "agy"})
    gate.role_targets = {"app": TARGET}
    return gate


def test_a_hook_that_speaks_during_the_look() -> None:
    for record in ("busy", ""):
        with tempfile.TemporaryDirectory(prefix="s1128u-") as raw, \
                mock.patch.object(restart_busy, "running_commands", lambda *_a: {}):
            store = PaneHookStateStore(Path(raw))
            if record:
                store.write(TARGET, record, source="gemini.PreInvocation", now=NOW - 7200)
            quiet = restart_busy.why_busy(gate_on(Path(raw)), TARGET)
            check(quiet == "", f"an idle agy pane, its record {record or 'missing'}, may be restarted: {quiet}")
            began = lambda: store.write(TARGET, "busy", source="gemini.PreInvocation", now=NOW)  # noqa: E731
            said = restart_busy.why_busy(gate_on(Path(raw), began), TARGET)
            check(said.startswith("is working: a hook spoke") or said.startswith("is working: its last hook"),
                  f"a turn that began during the look refuses it, the record before it {record or 'missing'}: {said!r}")


def test_a_command_must_be_there_twice() -> None:
    def asked(*looks: dict[int, int]) -> str:
        answers = iter(looks)
        with tempfile.TemporaryDirectory(prefix="s1128u-") as raw, \
                mock.patch.object(restart_busy, "running_commands", lambda *_a: next(answers)):
            PaneHookStateStore(Path(raw)).write(TARGET, "idle", source="gemini.Stop", now=NOW - 30)
            return restart_busy.why_busy(gate_on(Path(raw)), TARGET)

    check(asked({4200: 7}, {}) == "", "a command that ended between the looks does not refuse")
    check(asked({4200: 7}, {4200: 9}) == "", "nor does another that took over its pid")
    still = asked({4200: 7, 4201: 8}, {4200: 7})
    check("a command still running" in still and "4200" in still and "4201" not in still,
          f"one that is still there does, named alone: {still}")


def test_a_screen_that_cannot_be_read() -> None:
    with tempfile.TemporaryDirectory(prefix="s1128u-") as raw, \
            mock.patch.object(restart_busy, "running_commands", lambda *_a: {}), \
            mock.patch.object(PaneActivityGate, "is_busy", lambda *_a: False), \
            mock.patch.object(restart_busy, "_look", lambda *_a: None):
        PaneHookStateStore(Path(raw)).write(TARGET, "idle", source="codex.Stop", now=NOW - 30)
        gate = gate_on(Path(raw))
        said = restart_busy.why_busy(gate, TARGET)
        check(said.startswith("may be working: its screen could not be read"), f"nothing says that it is idle: {said!r}")
        gate._pane_pid = lambda _target: None
        check(restart_busy.why_busy(gate, TARGET) == "", "a pane that has ended has no screen to read, and nothing to end")


def test_codex_status_row() -> None:
    def shown(row: str) -> bool:
        return turn_screen.shows_turn([row, "", "› Ask Codex to do anything", "", "  ← for agents · ? for shortcuts"], 2)

    for row in ("• Working (3s • esc to interrupt)", "◦ Working (1m 05s • esc to interrupt) · 1 background terminal running",
                "• Reading the two files (2h 01m 09s • esc to interrupt)"):
        check(shown(row), f"a turn: {row}")
    for row in ("• The footer says esc to interrupt.", "› Working (3s • esc to interrupt)", "  Worked for 3s • 10:20"):
        check(not shown(row), f"no turn: {row}")


def test_the_age_is_readable() -> None:
    ages = {5: "5 s ago", 119: "119 s ago", 120: "2 min ago", 7199: "119 min ago", 7200: "2 h 0 min ago",
            11_100: "3 h 5 min ago", -4: "0 s ago"}
    said = {seconds: restart_busy._ago(seconds) for seconds in ages}
    check(said == ages, f"seconds, then minutes, then hours: {said}")


def main() -> int:
    test_a_hook_that_speaks_during_the_look()
    test_a_command_must_be_there_twice()
    test_a_screen_that_cannot_be_read()
    test_codex_status_row()
    test_the_age_is_readable()
    print(f"restart_busy_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
