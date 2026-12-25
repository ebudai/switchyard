"""SYRD-1128 probe: what an agy pane records, runs and shows when a turn is interrupted, offline.

Run as root of a private user and network namespace (loopback only):

    unshare -rn python3 interrupt_probe.py OUTDIR text|tool|background

The installed agy runs under Switchyard's real pane hooks with a stand-in model (SYRD-890's rig):

* text: the turn is interrupted (Escape) while the model's answer streams;
* tool: it is interrupted while its command, `sleep 600`, runs in the foreground;
* background: the command is left running by a turn that ends by itself (agy moves it to the background).

At each step the screen, the cursor, the pane state, the process tree under the pane (pid, parent, session, age,
command) and what restart-role would say are kept in summary.json. Nothing leaves the namespace and no real login is read.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(os.environ.get("PROBE_REPO") or Path(__file__).resolve().parents[3])
sys.path[:0] = [str(REPO / "tests/fixtures/syrd890_probe"), str(REPO / "tests/fixtures/syrd756_probe")]
import probe as base  # noqa: E402
from tool_probe import Rig890  # noqa: E402


VERDICT = """
import sys, time
sys.path.insert(0, sys.argv[1])
from scripts import restart_busy
from scripts.ticket_board.notify_listener import PaneActivityGate, PaneHookStateStore
gate = PaneActivityGate(state_store=PaneHookStateStore(sys.argv[2]), wall_time=lambda: time.time() + 3 * 3600)
print(restart_busy.why_busy(gate, sys.argv[3]))
"""


class Rig(Rig890):
    def tree(self) -> list[dict]:
        pane = int(self.tmux("display-message", "-p", "-t", base.TARGET, "#{pane_pid}").stdout.strip() or 0)
        rows = [line.split(None, 4) for line in base.sh("ps", "-eo", "pid,ppid,sid,etimes,args").stdout.splitlines()[1:]]
        under, more = {pane}, True
        while more:
            found = {int(r[0]) for r in rows if int(r[1]) in under} - under
            under |= found
            more = bool(found)
        return [{"pid": int(r[0]), "ppid": int(r[1]), "sid": int(r[2]), "etimes": int(r[3]), "args": r[4][:160]}
                for r in rows if int(r[0]) in under]

    def verdict(self) -> str:
        """What this tree's restart-role would refuse the pane with, its record read three hours later; "" for nothing."""
        env = {**os.environ, "HOME": str(self.home), "PATH": f"{self.wrap()}:{os.environ['PATH']}"}
        done = base.sh(sys.executable, "-B", "-c", VERDICT, str(REPO), str(self.state), base.TARGET, env=env)
        return done.stdout.strip() if done.returncode == 0 else f"FAILED: {done.stderr[-600:]}"

    def wrap(self) -> Path:
        """A `tmux` that reaches the probe's own server, for code that runs the bare name."""
        bindir = self.out / "bin"
        bindir.mkdir(exist_ok=True)
        (bindir / "tmux").write_text(f'#!/bin/sh\nexec /usr/bin/tmux -S {self.sock} "$@"\n')
        (bindir / "tmux").chmod(0o755)
        return bindir

    def look(self, name: str, ask: bool = True) -> None:
        rows = self.snap(name).splitlines()
        x, y, _pid = (self.out / f"screen_{name}.cursor").read_text().split()
        raw = next((json.loads(p.read_text()) for p in sorted(self.state.glob("*.json"))
                    if json.loads(p.read_text()).get("target") == base.TARGET), None)
        if ask:
            self.seen.setdefault("restart_role_says", {})[name] = self.verdict()
        self.seen.setdefault("steps", {})[name] = {
            "rows": rows, "cursor": [int(x), int(y)], "tree": self.tree(), "state": raw, "at": time.time()}

    def interrupt_probe(self, scenario: str) -> dict:
        try:
            env, cli, _resume = self.configure()
            self.install_hooks()
            self.seen["version"] = base.sh(cli[0], "--version", env=env).stdout.strip()[:120]
            self.start(env, cli, "start")
            time.sleep(10)
            self.look("ready")
            word = "PROBE-BUSY" if scenario == "text" else "PROBE-TOOL"
            self.type_line(f"{word} please start on the long task")
            time.sleep(3)
            self.look("busy", ask=scenario != "tool")  # agy moves a command to the background after 5 s: Escape first
            if scenario != "background":
                self.keys("Escape")
                time.sleep(2)
                self.look("interrupted")
                time.sleep(20)
            else:
                time.sleep(16)
            self.look("later")
            return self.seen
        finally:
            self.tmux("kill-server")
            if getattr(self, "mitm", None) is not None:
                self.mitm.terminate()
            (self.out / "summary.json").write_text(json.dumps(self.seen, indent=1, sort_keys=True, default=str) + "\n")


if __name__ == "__main__":
    out, scenario = Path(sys.argv[1]), sys.argv[2]
    subprocess.run(["ip", "link", "set", "lo", "up"], check=False, capture_output=True)
    Rig(out, "sleep 600").interrupt_probe(scenario)
    print(json.dumps({"summary": str(out / "summary.json")}))
