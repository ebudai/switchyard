"""SYRD-1128 probe: what a Codex pane shows before, during and after a turn, offline, at several widths.

Run as root of private user, network and process namespaces (loopback only; every process ends with the probe):

    unshare -rnpf --mount-proc --kill-child python3 codex_probe.py OUTDIR text|waiting|tool [CODEX]

CODEX is the program to run, so that an older version can be measured beside the installed one. It is started with the
flags Switchyard starts it with, under Switchyard's real pane hooks, against a stand-in model:

* text: the answer prints one line and then pauses, its request open;
* waiting: nothing of the answer has come yet;
* tool: a command, `sleep 600`, runs in the foreground.

The turn is looked at whole, at each of WIDTHS, and with a draft in the prompt; then it is interrupted (Escape), looked at
the same way, and the next turn ends by itself. summary.json keeps every screen, the pane's record, its process tree and
what restart-role would say with that record read three hours later.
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
import interrupt_probe  # noqa: E402
from interrupt_probe import base  # noqa: E402

WIDTHS = (120, 100, 80, 70, 60, 50, 40)
TOOL_MODEL = REPO / "tests/fixtures/syrd833_codex_code_mode/fake_responses.py"


class CodexRig(interrupt_probe.Rig):
    install_hooks = base.Rig.install_hooks

    def __init__(self, out: Path, codex: str) -> None:
        base.Rig.__init__(self, "codex", out)
        self.codex = codex

    def widths(self, name: str) -> None:
        for width in WIDTHS:
            self.tmux("resize-window", "-t", "probe", "-x", str(width), "-y", "45")
            time.sleep(0.8)
            self.look(f"{name} {width}", ask=False)
        self.tmux("resize-window", "-t", "probe", "-x", "160", "-y", "45")
        time.sleep(0.8)

    def codex_probe(self, scenario: str) -> dict:
        command = self.out / "command"
        command.write_text("sleep 600\n")
        model = [str(TOOL_MODEL), str(base.PORT), str(self.models)] if scenario == "tool" else \
            [str(base.HERE / "fake_models.py"), str(base.PORT), str(self.models), base.MODEL["codex"]]
        server = subprocess.Popen([sys.executable, *model], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={
            **os.environ, "PROBE_PARTIAL": "1" if scenario == "text" else "0", "PROBE_CMD_FILE": str(command)})
        try:
            time.sleep(0.5)
            env, cli, _resume = self.configure()
            cli[0] = self.codex
            self.install_hooks()
            self.seen["version"] = base.sh(cli[0], "--version", env=env).stdout.strip()[:120]
            self.seen["scenario"] = scenario
            self.start(env, cli, "start")
            time.sleep(8)
            self.look("ready")
            self.widths("ready")
            self.type_line("run it please" if scenario == "tool" else "PROBE-BUSY please start on the long task")
            time.sleep(4)
            self.look("busy")
            self.widths("busy")
            self.keys("-l", "a draft")
            time.sleep(1)
            self.look("busy, a draft typed", ask=False)
            self.keys(*["BSpace"] * 7)
            time.sleep(1)
            self.look("busy, later")
            self.keys("Escape")
            time.sleep(2)
            self.look("interrupted")
            self.widths("interrupted")
            self.type_line("PROBE-AFTER and now")
            time.sleep(5)
            self.look("ended")
            return self.seen
        finally:
            self.tmux("kill-server")
            server.terminate()
            (self.out / "summary.json").write_text(json.dumps(self.seen, indent=1, sort_keys=True, default=str) + "\n")


if __name__ == "__main__":
    out = Path(sys.argv[1]).resolve()
    out.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ip", "link", "set", "lo", "up"], check=False, capture_output=True)
    CodexRig(out, sys.argv[3] if len(sys.argv) > 3 else "codex").codex_probe(sys.argv[2])
    print(json.dumps({"summary": str(out / "summary.json")}))
