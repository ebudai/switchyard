"""SYRD-1183 probe: how long a CLI's screen still shows a turn after its Stop hook has said that the turn ended.

Run as root of private user, network and process namespaces (loopback only; every process ends with the probe):

    unshare -rnpf --mount-proc --kill-child python3 turn_end_probe.py claude|codex OUTDIR [TURNS]

The installed CLI runs under Switchyard's real pane hooks against a stand-in model (SYRD-756's rig) and answers short
prompts. The pane is captured every 20 ms or so. For each turn: when the pane's record was written idle, and when the
screen last said "esc to interrupt", in ms after that write (negative: gone before it).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "syrd756_probe"))
import probe as base  # noqa: E402

HINT = "esc to interrupt"


def measure(rig: base.Rig, turns: int) -> list[dict]:
    seen = []
    for number in range(turns):
        began = time.time()
        rig.type_line(f"PROBE-T{number} hello")
        last, first, ended = None, None, None
        while time.time() < began + 12:
            at, shown = time.time(), HINT in rig.screen()
            if shown:
                first, last = first or at, at
            state = rig.pane_state()
            if state.get("state") == "idle" and float(state.get("updated_at") or 0) > began:
                ended = float(state["updated_at"])
                if time.time() > ended + 2.0 and not shown:
                    break
        seen.append({"turn": number, "source": rig.pane_state().get("source"), "hint_seen": first is not None,
                     "hint_after_stop_ms": None if last is None or ended is None else round((last - ended) * 1000)})
    return seen


def main() -> int:
    runtime, out, turns = sys.argv[1], Path(sys.argv[2]).resolve(), int(sys.argv[3]) if len(sys.argv) > 3 else 6
    out.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ip", "link", "set", "lo", "up"], check=False, capture_output=True)
    rig = base.Rig(runtime, out)
    server = subprocess.Popen([sys.executable, str(base.HERE / "fake_models.py"), str(base.PORT), str(rig.models),
                               base.MODEL[runtime]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=os.environ)
    try:
        time.sleep(0.5)
        env, cli, _resume = rig.configure()
        rig.install_hooks()
        version = base.sh(cli[0], "--version", env=env).stdout.strip()[:120]
        rig.start(env, cli, "start")
        time.sleep(8)
        result = {"version": version, "turns": measure(rig, turns), "screen": rig.screen().splitlines()[-6:]}
    finally:
        rig.tmux("kill-server")
        server.terminate()
    (out / "summary.json").write_text(json.dumps(result, indent=1) + "\n")
    print(json.dumps(result, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
