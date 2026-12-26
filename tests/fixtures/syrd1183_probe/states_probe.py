"""SYRD-1183 probe: what Codex and Claude Code show in the states a person can leave a pane in, during a turn and after it.

Run as root of private user, network and process namespaces (loopback only; every process ends with the probe):

    unshare -rnpf --mount-proc --kill-child python3 states_probe.py OUTDIR codex|claude waiting|text|tool|quote [widths|steer]

The installed CLI runs with the flags Switchyard starts it with, under its real pane hooks, against a stand-in model:

* waiting: nothing of the answer has come yet;
* text: the answer has paused after its first line;
* tool: Codex runs a command, `sleep 600`;
* quote: turns that have ended, whose answer or command quotes Codex's status row.

`widths` looks at the turn, its interruption and the help over each in narrower panes. `steer` types into the turn with
Enter, and gives Codex a command it refuses while a turn runs.

screens.json keeps each screen, its cursor and the pane's record.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(os.environ.get("PROBE_REPO") or Path(__file__).resolve().parents[3])
sys.path.insert(0, str(REPO / "tests/fixtures/syrd1128_probe"))
from interrupt_probe import base  # noqa: E402

ROW = "Working (3s • esc to interrupt)"
WIDTHS = (100, 60, 50, 44, 36, 28, 22)
TOOL_MODEL = REPO / "tests/fixtures/syrd833_codex_code_mode/fake_responses.py"


class States(base.Rig):
    def __init__(self, runtime: str, out: Path) -> None:
        super().__init__(runtime, out)
        self.seen: dict = {"screens": {}}

    def look(self, name: str) -> None:
        time.sleep(1.2)
        rows = self.tmux("capture-pane", "-p", "-t", base.TARGET).stdout.splitlines()
        x, y = self.tmux("display-message", "-p", "-t", base.TARGET, "#{cursor_x} #{cursor_y}").stdout.split()
        state = self.pane_state() or {}
        self.seen["screens"][name] = {"rows": rows, "cursor": [int(x), int(y)], "record": [state.get("state"), state.get("source")]}

    def help_over(self, name: str) -> None:
        self.keys("?")
        self.look(name)
        self.keys("?" if self.runtime == "codex" else "BSpace")
        time.sleep(1)

    def widths(self, name: str) -> None:
        for width in WIDTHS:
            self.tmux("resize-window", "-t", "probe", "-x", str(width), "-y", "45")
            self.look(f"{name}, {width} columns")
            self.help_over(f"{name}, help open, {width} columns")
        self.tmux("resize-window", "-t", "probe", "-x", "120", "-y", "45")

    def states(self, scenario: str, more: str) -> None:
        model = self.out / "model.py"
        reply = f"• {ROW}" if scenario == "quote" else "PROBE-REPLY ok"
        model.write_text((base.HERE / "fake_models.py").read_text().replace('REPLY = "PROBE-REPLY ok"', f"REPLY = {reply!r}"))
        command = self.out / "command"
        command.write_text("sleep 600\n")
        argv = [str(TOOL_MODEL), str(base.PORT), str(self.models)] if scenario == "tool" else \
            [str(model), str(base.PORT), str(self.models), base.MODEL[self.runtime]]
        server = subprocess.Popen([sys.executable, *argv], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={
            **os.environ, "PROBE_PARTIAL": "0" if scenario == "waiting" else "1", "PROBE_CMD_FILE": str(command)})
        try:
            time.sleep(0.5)
            env, cli, _resume = self.configure()
            self.install_hooks()
            self.seen["version"] = base.sh(cli[0], "--version", env=env).stdout.strip()[:120]
            self.start(env, cli, "start")
            time.sleep(9)
            if scenario == "quote":
                self.type_line("PROBE-AFTER hello")
                time.sleep(4)
                self.look("an answer that is the status row")
                for said, text in (("a command that prints the status row", f"echo '{ROW}'"),
                                   ("a command that names it and prints nothing", f"true '{ROW}'"),
                                   ("a command that prints it with its dot", f"echo '• {ROW}'")):
                    self.keys("-l", "!")
                    time.sleep(0.5)
                    self.type_line(text)
                    time.sleep(3)
                    self.look(said)
                return
            self.type_line("run it please" if scenario == "tool" else "PROBE-BUSY please start on the long task")
            time.sleep(4)
            self.look("busy")
            if more == "widths":
                self.widths("busy")
                self.keys("Escape")
                time.sleep(1)
                self.widths("interrupted")
                return
            if more == "steer":
                for text in ("steered words", "/model", "/clear"):
                    self.type_line(text)
                    self.look(f"busy, then {text}")
                return
            time.sleep(3)
            self.look("busy, 4 s later")
            self.help_over("busy, help open")
            for count in (1, 2):
                self.keys("-l", f"queued words {count}")
                time.sleep(0.5)
                self.look(f"busy, draft {count}")
                self.keys("Tab" if self.runtime == "codex" else "Enter")
                self.look(f"busy, {count} queued")
            self.keys("Escape")
            self.look("Escape")
            time.sleep(4)
            self.look("Escape, 5 s later")
            self.keys("Escape")
            self.look("Escape twice")
            self.help_over("Escape twice, help open")
        finally:
            self.tmux("kill-server")
            server.terminate()
            (self.out / "screens.json").write_text(json.dumps(self.seen, indent=1, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    out = Path(sys.argv[1]).resolve()
    out.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ip", "link", "set", "lo", "up"], check=False, capture_output=True)
    States(sys.argv[2], out).states(sys.argv[3], (sys.argv[4:] or [""])[0])
