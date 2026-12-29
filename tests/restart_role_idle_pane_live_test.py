#!/usr/bin/env python3
"""SYRD-1128: `restart-role` restarts an idle pane whose record cannot say so, and still refuses one at work.

On 2026-12-24 it refused four idle backup panes as "working": three sat at their prompt after an interrupted turn, which
runs no hook on agy, so their record said busy for ever; one had no record at all.

The restart command, the activity gate, /proc and the tmux server (private, its socket named on every call) are real, and
so are the commands running under the panes. The CLIs are stand-ins under their own names that draw screens recorded from
the real ones: agy 1.6.1 (tests/fixtures/syrd1128_agy_interrupt.json, with the records and process trees it left), Codex
0.180.0 (syrd1128_codex_screens.json), Claude Code and Codex 0.166 (syrd756_interrupt_screens.json). Only the gate's clock
is moved: a record written now is read three hours later.

* **Restarted:** agy after an interrupted turn, and agy and Codex with no record -- all three through to a new registered
  process; every CLI idle with no record; Claude and Codex after an interrupted turn, as before; each CLI beside its own
  helpers; and an idle Director.
* **Refused, for Claude, Codex and agy alike:** a turn whose screen moves, whatever the record says; a turn that began
  just now, drawn or not; a turn whose screen has paused, its record old or missing; and a command still running, after a
  turn that ended, after one that was interrupted, and with no record. The refusal names the command. For Claude and Codex
  a paused turn is refused with an idle record too: the gate writes one for Codex once the busy one is old.
* **Said as it is:** a refusal that rests on an old record says so, with its age; one that rests on what is seen does not.

Every case runs, and all that failed are named together, so a run on the code before the change shows each of them.
"""

from __future__ import annotations

import io
import json
import multiprocessing
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
sys.dont_write_bytecode = True

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402
import fixture_processes  # noqa: E402

isolate_tmux_bus()

LATER = 3 * 3600.0
OLD, AGE = "rests on an old record, not on work seen now", "3 h 0 min ago"
AGY = json.loads((ROOT / "tests/fixtures/syrd1128_agy_interrupt.json").read_text())["screens"]
CODEX = json.loads((ROOT / "tests/fixtures/syrd1128_codex_screens.json").read_text())["screens"]
OTHERS = json.loads((ROOT / "tests/fixtures/syrd756_interrupt_screens.json").read_text())["screens"]
TURN = {"agy": "gemini.PreInvocation", "claude": "claude.UserPromptSubmit", "codex": "codex.UserPromptSubmit"}
END = {"agy": "gemini.Stop", "claude": "claude.Stop", "codex": "codex.Stop"}
SCREENS = {
    "agy": {"idle": AGY["ready"], "interrupted": AGY["interrupted_answer"], "turn": AGY["answering"],
            "stopped command": AGY["interrupted_command"], "background": AGY["background"]},
    "codex": {"idle": CODEX["ready"], "interrupted": CODEX["interrupted"], "turn": CODEX["answer paused"]},
    "claude": {"idle": OTHERS["claude"]["idle"], "interrupted": OTHERS["claude"]["interrupted"], "turn": OTHERS["claude"]["busy"]}}
DIRECTOR = "idle, in the pane a listener that has just started would hold: the Director's"
SHOWN = 'its screen shows a turn ("esc to interrupt")'
#: How each CLI starts a tool command (measured): agy in the pane's session, the others in one of its own.
COMMAND = {"agy": "in", "claude": "own", "codex": "own"}

STAND_IN = r'''
import json, os, signal, subprocess, sys, time
if "--version" in sys.argv:
    print("9.9.9"); raise SystemExit
case = json.load(open(os.environ["STAND_IN_CASE"]))
kids = []
def end(*_):
    for kid in kids:
        os.killpg(kid.pid, signal.SIGKILL) if os.getpgid(kid.pid) == kid.pid else kid.kill()
    raise SystemExit
for sig in (signal.SIGHUP, signal.SIGTERM):
    signal.signal(sig, end)
P, S, N, py = subprocess.PIPE, subprocess.STDOUT, subprocess.DEVNULL, "/usr/bin/python3"
# A helper with a child of its own, as Codex's app-server and Claude's daemon have while they serve.
wait = "import subprocess, time; subprocess.Popen(['sleep', '600']); time.sleep(600)"
def draw(tick):
    rows = list(case["rows"])
    if case.get("moves"):
        rows[0] = f"working {tick}"
    x, y = case["cursor"]
    sys.stdout.write("\x1b[2J\x1b[H" + "\r\n".join(rows) + f"\x1b[{y + 1};{x + 1}H"); sys.stdout.flush()
draw(0)
for kind in case.get("runs", ()):
    kids.append({
        "own": lambda: subprocess.Popen(["sleep", "600"], stdin=N, stdout=P, stderr=S, start_new_session=True),
        "in": lambda: subprocess.Popen(["sleep", "600"], stdin=P, stdout=P, stderr=S),
        "in, output to a file": lambda: subprocess.Popen(["sleep", "600"], stdin=P, stdout=open("/dev/null", "w"), stderr=P),
        "mcp server": lambda: subprocess.Popen(["sleep", "600"], stdin=P, stdout=P, stderr=P),
        "app-server": lambda: subprocess.Popen(["codex", "-c", wait, "app-server"], executable=py, start_new_session=True),
        "code-mode host": lambda: subprocess.Popen(["codex-code-mode-host", "-c", wait], executable=py),
        "daemon": lambda: subprocess.Popen(["claude", "daemon", "run"], executable=py, cwd=os.environ["STAND_IN_DIR"],
                                           start_new_session=True),
    }[kind]())
with open(os.environ["STAND_IN_CASE"] + ".pids", "a") as pids:
    pids.write("".join(f"{kid.pid}\n" for kid in kids))
tick = 0
while True:
    time.sleep(0.2 if case.get("moves") else 60)
    tick += 1
    draw(tick)
'''


class Case:
    """One pane: the CLI, its screen, what its record says and when, what runs under it, and what the restart says."""

    def __init__(self, name: str, cli: str, screen: str, record: str = "", *, fresh: bool = False, moves: bool = False,
                 runs: tuple[str, ...] = (), said: tuple[str, ...] = (), never: tuple[str, ...] = (), source: str = "",
                 drawn: Any = None, restart: bool = False, configured: str = "") -> None:
        self.name, self.cli, self.record, self.fresh, self.said, self.never = f"{cli}: {name}", cli, record, fresh, said, never
        self.source = source or {"busy": TURN, "idle": END}.get(record, {}).get(cli, "")
        self.restart, self.configured = restart, configured or cli  # on a fallback the pane runs another CLI
        drawn = drawn or SCREENS[cli][screen]
        self.screen = {"rows": drawn["rows"], "cursor": drawn["cursor"], "moves": moves, "runs": list(runs)}
        self.role = ""


def cases() -> list[Case]:
    out: list[Case] = []
    for cli in ("agy", "claude", "codex"):
        command = (COMMAND[cli],)
        out += [
            Case("idle after an interrupted turn", cli, "interrupted", "busy", restart=cli == "agy"),
            Case("idle with no record", cli, "idle", restart=cli != "claude"),
            Case("idle after a turn that ended", cli, "idle", "idle"),
            Case("a turn, its record old and its screen moving", cli, "turn", "busy", moves=True,
                 said=("its screen is changing",) if cli == "agy" else (SHOWN,), never=(OLD,)),
            Case("a turn with no record, its screen moving", cli, "turn", moves=True,
                 said=("its screen is changing",), never=(OLD,)),
            Case("a turn that began just now", cli, "turn", "busy", fresh=True,
                 said=(f"is working: its last hook ({TURN[cli]}) said busy ",), never=(OLD,)),
            Case("a turn that began just now, nothing of it drawn yet", cli, "interrupted", "busy", fresh=True,
                 said=(f"is working: its last hook ({TURN[cli]}) said busy ",), never=(OLD,)),
            Case("a turn with no record, its screen paused", cli, "turn",
                 said=("has no recorded state, and its screen does not show an idle prompt",) if cli == "agy" else (SHOWN,)),
            Case("a command left by an interrupted turn", cli, "interrupted", "busy", runs=command,
                 said=("a command still running from its pane", " sleep)"), never=(OLD,)),
            Case("a command left by a turn that ended", cli, "idle", "idle", runs=command,
                 said=("a command still running from its pane", " sleep)")),
            Case("a command with no record", cli, "idle", runs=command,
                 said=("a command still running from its pane", " sleep)")),
        ]
    question = {"rows": ["Do you trust the contents of this project?", "", "> 1. Yes, I trust this folder", "  2. No, exit", "",
                         "enter select · esc back"], "cursor": [0, 2]}
    draft = {"rows": [AGY["ready"]["rows"][0], "> half a message", *AGY["ready"]["rows"][2:]], "cursor": [16, 1]}
    cut = {"rows": [*OTHERS["claude"]["idle"]["rows"][:44], "  ⏵⏵ bypass permissions on · esc to inter…"],
           "cursor": OTHERS["claude"]["idle"]["cursor"]}
    for cli, idle in (("claude", "claude.Stop"), ("codex", "listener.stale_codex_busy_recovery")):
        out += [Case("a turn, its record old and its screen paused", cli, "turn", "busy", said=(SHOWN,), never=(OLD,)),
                Case("a turn, its record idle and its screen paused", cli, "turn", "idle", source=idle, said=(SHOWN,))]
    for name, record in (("no record", ""), ("an old record", "busy"), ("an idle record", "idle")):
        out.append(Case(f"a turn with nothing answered yet, {name}, its screen still", "codex", "", record,
                        drawn=CODEX["nothing answered yet"], said=(SHOWN,)))
    old = OTHERS["codex"]
    out += [
        Case("a paused turn, 40 columns", "codex", "", "busy", drawn=CODEX["answer paused, 40 columns"], said=(SHOWN,)),
        Case("a paused turn with a draft in its prompt", "codex", "", "busy", drawn=CODEX["answer paused, a draft typed"],
             said=("has text in its prompt that was not sent",)),
        Case("a resumed conversation with no record, its earlier prompts on screen", "codex", "", drawn=CODEX["resumed"]),
        Case("idle with no record, 50 columns", "codex", "", drawn=CODEX["ready, 50 columns"]),
        Case("0.166, idle with no record", "codex", "", drawn=old["idle"]),
        Case("0.166, interrupted", "codex", "", "busy", drawn=old["interrupted"]),
        Case("0.166, a paused turn with no record", "codex", "", drawn=old["busy"], said=("does not show an idle prompt",)),
        Case("a screen with no footer, no record", "codex", "", drawn={**CODEX["ready"], "rows": CODEX["ready"]["rows"][:-2]},
             said=("does not show an idle prompt",)),
        Case("a conversation about a turn's footer", "claude", "", "idle", drawn={
            **OTHERS["claude"]["idle"], "rows": ["● The footer says esc to interrupt.", *OTHERS["claude"]["idle"]["rows"][1:]]}),
        Case("idle after its command was interrupted", "agy", "stopped command", "busy"),
        Case("idle after an interrupted turn, on a role configured for Claude", "agy", "interrupted", "busy",
             configured="claude"),
        Case("idle with no record, on a role configured for Claude", "agy", "idle", configured="claude"),
        Case("a command left by a turn that ended, on a role configured for Claude", "agy", "idle", "idle", runs=("in",),
             configured="claude", said=("a command still running from its pane",)),
        Case("a turn, its record old and its screen paused", "agy", "turn", "busy",
             said=(OLD, f"gemini.PreInvocation) said busy {AGE}", "its screen does not show an idle prompt")),
        Case("its list of running commands on screen", "agy", "background", "busy", said=(OLD, AGE)),
        Case("a command with its output in a file", "agy", "interrupted", "busy", runs=("in, output to a file",),
             said=("a command still running from its pane",)),
        Case("its MCP server beside it", "agy", "interrupted", "busy", runs=("mcp server",)),
        Case("a question with no record", "agy", "idle", drawn=question,
             said=("its screen shows a folder-trust question", "trust the role's own worktree"), never=("no recorded state",)),
        Case("text in its prompt", "agy", "idle", "busy", drawn=draft, said=("has text in its prompt that was not sent",), never=(OLD,)),
        Case(DIRECTOR, "claude", "idle", "idle"),
        Case("a turn in the Director's pane, its record idle and its screen paused", "claude", "turn", "idle", said=(SHOWN,)),
        Case("a footer that counts a running shell, no record", "claude", "", drawn={
            **OTHERS["claude"]["idle"], "rows": [*OTHERS["claude"]["idle"]["rows"][:44],
                                                 "  ⏵⏵ bypass permissions on · 1 shell · ↓ to manage"]},
             said=("does not show an idle prompt",)),
        Case("a footer cut before its working sign", "claude", "idle", drawn=cut, said=("does not show an idle prompt",)),
        Case("its app-server and code-mode host beside it", "codex", "idle", runs=("app-server", "code-mode host")),
        Case("its background-session daemon beside it", "claude", "idle", "idle", runs=("daemon",)),
        Case("a permission prompt recorded long ago", "claude", "idle", "blocked", source="claude.Notification.permission_prompt",
             said=(OLD, f"said blocked {AGE}")),
        Case("a runtime whose screen is not read, its record old", "claude", "idle", "busy", source="hermes.pre_llm_call",
             said=(OLD, f"hermes.pre_llm_call) said busy {AGE}", "quit its CLI in the pane")),
    ]
    for at, case in enumerate(out):
        case.role = f"r{at}"
    return out


def main() -> int:
    from scripts import role_restart, role_self_restart
    from scripts import team_launcher as launcher
    from scripts.ticket_board import pane_activity_gate as gate_mod
    from scripts.ticket_board.notify_listener import PaneHookStateStore
    from scripts.ticket_board.peer_identity import read_process

    tmp = Path(tempfile.mkdtemp(prefix="s1128."))
    for name, sub in (("HOME", "home"), ("XDG_STATE_HOME", "home/.local/state"), ("XDG_CONFIG_HOME", "home/.config")):
        (tmp / sub).mkdir(parents=True, exist_ok=True)
        os.environ[name] = str(tmp / sub)
    os.environ.pop("TMUX", None)
    os.environ["TMUX_TMPDIR"] = str(tmp / "tmux")
    socket = tmp / "tmux" / f"tmux-{os.getuid()}" / "default"
    socket.parent.mkdir(mode=0o700, parents=True)
    real_tmux = shutil.which("tmux")
    assert real_tmux, "no tmux binary on PATH"

    def tmux(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([real_tmux, "-S", str(socket), *args], capture_output=True, text=True)

    bindir, panes = tmp / "bin", tmp / "panes"
    bindir.mkdir()
    panes.mkdir()
    (tmp / "stand_in.py").write_text(STAND_IN)
    (tmp / "daemon").write_text("import subprocess, time; subprocess.Popen(['sleep', '600']); time.sleep(600)\n")
    (bindir / "tmux").write_text(f'#!/bin/sh\nexec {shlex.quote(real_tmux)} -S {shlex.quote(str(socket))} "$@"\n')
    for cli in SCREENS:
        (bindir / cli).write_text(f'#!/bin/bash\nexec -a {cli} /usr/bin/python3 -I {tmp / "stand_in.py"} "$@"\n')
    for program in bindir.iterdir():
        program.chmod(0o755)
    os.environ["PATH"] = f"{bindir}:{os.environ['PATH']}"

    todo = cases()
    roles = []
    for slot, case in enumerate(todo):
        (tmp / case.role).mkdir()
        (tmp / f"{case.role}.json").write_text(json.dumps(case.screen))
        roles.append({"role": case.role, "slot": slot, "workdir": str(tmp / case.role), "cli": [str(bindir / case.configured)],
                      "live_commands": [case.configured], "env": {"STAND_IN_CASE": str(tmp / f"{case.role}.json"),
                                                           "STAND_IN_DIR": str(tmp), "PATH": os.environ["PATH"]}})
    path = tmp / "p1128.json"
    path.write_text(json.dumps({"project": "p1128", "board_url": "http://127.0.0.1:1/",
                                "session_dir": str(tmp / "sessions"), "roles": roles}))
    config = launcher.load_project_config("p1128", path)
    by_name = {role.role: role for role in config.roles}
    store = PaneHookStateStore(panes)

    def opener(url: str, timeout: float = 0):
        def registered(role: Any) -> dict:
            pane = read_process(launcher.pane_pid_for_role(role) or 0)
            return {"process_pid": pane.pid, "process_start_time": pane.start_time, "generation": 2} if pane else {}
        body = {
            "workflow": lambda: {"document": {"roles": [{"name": name, "active": True} for name in by_name]}},
            "runtime-assignments": lambda: {"assignments": {name: registered(role) for name, role in by_name.items()}},
            "reservations": lambda: {"reservations": {}},
            "execution-leases": lambda: {"leases": []},
            "provider-holds": lambda: {"holds": []},
            # A pane on another CLI than the role's own is one on a fallback, and the board records it (SYRD-1184).
            "provider-fallbacks": lambda: {"roles": [
                {"role": case.role, "mode": "fallback", "active_runtime": case.cli, "active_model": ""}
                for case in todo if case.cli != case.configured]},
        }[url.split("/api/", 1)[1]]()
        return io.BytesIO(json.dumps(body).encode())

    def start(case: Case) -> None:
        role = by_name[case.role]
        made = tmux("new-session", "-d", "-x", "160", "-y", "46", "-s", role.target.split(":")[0], "-c", str(role.workdir),
                    "env", f"STAND_IN_CASE={tmp / case.role}.json", f"STAND_IN_DIR={tmp}", str(bindir / case.cli))
        assert made.returncode == 0, made.stderr
        last = [row for row in case.screen["rows"] if row.strip()][-1].rstrip()
        for _ in range(100):
            if (tmp / f"{case.role}.json.pids").exists() and last in tmux("capture-pane", "-p", "-t", role.target).stdout:
                break
            time.sleep(0.1)
        else:
            raise AssertionError(f"{case.name}: the stand-in did not draw its screen")
        if case.record:
            store.write(role.target, case.record, source=case.source, now=time.time() + (LATER - 5 if case.fresh else 0))

    def ask(case: Case) -> str:
        """What is wrong with this case; '' when nothing is."""
        role, said = by_name[case.role], []
        before = read_process(launcher.pane_pid_for_role(role))
        code = role_restart.restart_role_command(config, config_path=path, role_name=case.role, runner=subprocess.run,
                                                 opener=opener, print_func=said.append, dry_run=not case.restart)
        after, text = read_process(launcher.pane_pid_for_role(role) or 0), "\n".join(said)
        same = after is not None and (after.pid, after.start_time) == (before.pid, before.start_time)
        if case.said:
            wrong = code != 1 or not same or [w for w in case.said if w not in text] or [w for w in case.never if w in text]
        elif case.restart:
            wrong = code != 0 or same or after is None or "restarted" not in text
        else:
            wrong = code != 0 or not same or "would restart" not in text
        expected = f"refused with {case.said}{f', without {case.never}' if case.never else ''}" if case.said else "restarted"
        return f"{case.name}: expected {expected}; exit {code}, pane {before} -> {after}: {text}" if wrong else ""

    def ask_all() -> list[str]:
        """`ask` for every case, each in a process of its own, forked with no other thread running: a launch swaps the
        whole environment of its process for a moment, and another thread's `tmux` would then find neither the wrapper
        nor the private server, but the host's own."""
        # Forked, never exec'd, so the run's mark does not show on it: it ends with this process (SYRD-1270).
        dies_with_test = fixture_processes.child_dies_with_this_process()

        def child(case: Case) -> None:
            dies_with_test()
            try:
                answer = ask(case)
            except BaseException:  # noqa: BLE001 - said by the parent, with the case's name
                answer = f"{case.name}: {traceback.format_exc()}"
            (tmp / f"{case.role}.answer").write_text(answer)

        kids: list[Any] = []
        for case in todo:
            while sum(kid.is_alive() for kid in kids) >= 8:
                time.sleep(0.05)
            kids.append(multiprocessing.get_context("fork").Process(target=child, args=(case,)))
            kids[-1].start()
        for kid in kids:
            kid.join()
        told = [(case, tmp / f"{case.role}.answer") for case in todo]
        return [file.read_text() if file.exists() else f"{case.name}: its process gave no answer" for case, file in told]

    clock = dict(gate_mod.PaneActivityGate.__init__.__kwdefaults__, wall_time=lambda: time.time() + LATER,
                 director_target=next(by_name[case.role].target for case in todo if case.name == f"claude: {DIRECTOR}"))
    try:
        assert tmux("-f", "/dev/null", "new-session", "-d", "-x", "160", "-y", "46", "-s", "keep").returncode == 0
        tmux("set-option", "-g", "default-size", "160x46")
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(start, todo))
        # The caller's authority is role_restart_test's subject: this process is no pane of the project's.
        with mock.patch.object(role_restart, "caller_authority", lambda *a, **k: ""), \
                mock.patch.object(launcher, "default_pane_state_dir_for_user", lambda *a, **k: panes), \
                mock.patch.object(role_self_restart, "lock_path", lambda c, r: tmp / "locks" / f"{r.role}.lock"), \
                mock.patch.object(gate_mod.PaneActivityGate.__init__, "__kwdefaults__", clock):
            wrong = [answer for answer in ask_all() if answer]
        if wrong:
            raise AssertionError(f"FAILED CHECK: {len(wrong)} of {len(todo)} panes:\n" + "\n".join(wrong))
    finally:
        kids = [int(pid) for left in tmp.glob("*.pids") for pid in left.read_text().split()]
        ours = [(pid, process.start_time) for pid in kids if (process := read_process(pid)) is not None]
        tmux("kill-server")
        time.sleep(0.5)
        for pid, started in ours:  # a stand-in ends its own commands; one that was killed outright could not
            process = read_process(pid)
            if process is not None and process.start_time == started:
                os.killpg(pid, signal.SIGKILL) if os.getpgid(pid) == pid else os.kill(pid, signal.SIGKILL)
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"restart_role_idle_pane_live_test: {len(todo)} panes ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
