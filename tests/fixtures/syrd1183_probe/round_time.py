"""How long a round of the listener takes over six real panes, by what they show (SYRD-1183's numbers).

Copy it to tests/zz_round_time_test.py of a checkout that has tests/listener_turn_screen_live_test.py, and run it with
tests/sweep.py, which gives it a sandbox. Each round starts from the same records. Nothing is due, so a round is its looks.
"""
import logging
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import listener_turn_screen_live_test as live  # noqa: E402

ROUNDS = 7


def main() -> int:
    from temporary_cluster import temporary_cluster

    logging.disable(logging.WARNING)
    idle = {role: (name, cli, ("idle", {"agy": "gemini.Stop"}.get(cli, f"{cli}.Stop")), screen)
            for role, (name, cli, _record, screen) in live.SERVED.items()}
    with temporary_cluster(prefix="s1183.", shutdown="immediate") as cluster, tempfile.TemporaryDirectory(prefix="s1183t.") as raw:
        rig = live.Rig(Path(raw), cluster)
        try:
            for name, panes in (("idle", idle), ("a turn on the screen, record old", live.HELD[0]), ("interrupted, record old", live.SERVED)):
                rig.start(panes)
                listener = rig.listen(panes)
                gate = listener.activity_gate.__self__
                rounds, looks = [], {}
                for _round in range(ROUNDS + 1):
                    for role, (_n, _c, (state, source), _s) in panes.items():
                        rig.store.write(f"pgu-{role}:0.0", state, source=source, now=time.time() - 200)
                    began = time.monotonic()
                    listener.listen_once(max_notifications=1000)
                    rounds.append(time.monotonic() - began)
                for role, (what, _c, (state, source), _s) in panes.items():
                    rig.store.write(f"pgu-{role}:0.0", state, source=source, now=time.time() - 200)
                    began = time.monotonic()
                    gate.is_busy(f"pgu-{role}:0.0")
                    looks[what] = round(time.monotonic() - began, 2)
                print(f"TIME {name}: round median {statistics.median(rounds[1:]):.2f} s, max {max(rounds[1:]):.2f} s; one look: {looks}")
                rig.stop(panes)
        finally:
            rig.tmux("kill-server")
            rig.server.shutdown()
            rig.server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
