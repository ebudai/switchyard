#!/usr/bin/env python3
"""SYRD-1063: prove per-ticket complexity switching from a deployed release's real listener process.

Starts the real `scripts/ticket-board-notify-listener` as its own process (`python3 -E -s -B`)
from a release laid out as deployed (`<release>/scripts/` only, with nothing of the repository
root on `sys.path` or `PYTHONPATH`):

1. Rated ticket (complexity=1) on an ephemeral `agy` implementer configured on `gemini-4-neon-high`
   switches the pane to `gemini-helium-high` and records `applied=True`.
2. Next unrated ticket switches the pane back to the saved model `gemini-4-neon-high`.
3. Changing the saved model in the project config file (as `switchyard set-role-runtime` does)
   from `gemini-4-neon-high` to `gemini-4-neon-medium` while the listener keeps running (no restart)
   is respected immediately: a rated ticket switches to `gemini-helium-high`, and the following
   unrated ticket switches to the NEW saved model `gemini-4-neon-medium` (never the old one).
4. When the saved model cannot be read (missing/corrupt project config), the listener never
   substitutes a remembered model: it leaves the pane as it is (no switch helper invoked) and
   logs why.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import fixture_processes  # SYRD-1252: the stand-ins are started through it
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

# Hermetic: strip live pane variables before importing board modules.
for _k in [k for k in os.environ if k.startswith(("TICKET_BOARD_", "PGU_", "SWITCHYARD_")) or k in ("TMUX", "TMUX_PANE")]:
    del os.environ[_k]

import psycopg  # noqa: E402
from pull_claim_postgres_test import build as pull_build  # noqa: E402
from pull_scheduling_policy_test import pull_document  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from ticket_context_restore_test import TARGETS, fixture  # noqa: E402
from scripts.ticket_board import read_client, write_client  # noqa: E402
from scripts.ticket_board.pane_state import PaneHookStateStore  # noqa: E402
from scripts.ticket_board.peer_identity import read_process  # noqa: E402

CHECKS = 0
AUTHOR = "app"
PROJECT = "pgu"

#: Stand-in for `<release>/scripts/provider_fallback_switch.py` inside the temporary deployed release.
#: Spawns a real dummy process carrying `--model <target>` in `/proc/<pid>/cmdline`, updates
#: `role_runtime_assignments` in Postgres and the pane hook state file, logs the invocation, and
#: prints the JSON `applied` answer.
STANDIN_SWITCH = """#!/usr/bin/env python3
import argparse, json, os, signal, subprocess, sys, time
from pathlib import Path
import psycopg

parser = argparse.ArgumentParser()
parser.add_argument("action")
parser.add_argument("project")
parser.add_argument("--config", required=True)
parser.add_argument("--role", required=True)
parser.add_argument("--runtime", default="")
parser.add_argument("--model", default="")
parser.add_argument("--effort", default="")
parser.add_argument("--billing", default="")
parser.add_argument("--resume-session", default="")
args = parser.parse_args()

log_file = Path(os.environ["SYRD_DEPLOYED_SWITCH_LOG"])
pid_file = Path(os.environ["SYRD_DEPLOYED_PANE_PID_FILE"])
state_file = Path(os.environ["SYRD_DEPLOYED_PANE_STATE_FILE"])
db_url = os.environ["SYRD_DEPLOYED_ADMIN_DB_URL"]
target = os.environ["SYRD_DEPLOYED_ROLE_TARGET"]

# Kill previous dummy pane process if still running.
if pid_file.exists():
    try:
        old_pid = int(pid_file.read_text(encoding="utf-8").strip())
        os.kill(old_pid, signal.SIGTERM)
    except Exception:
        pass

# Spawn a real dummy process whose /proc/<pid>/cmdline holds --model <model>.
argv = [sys.executable, "-c", "import time; time.sleep(300)", "--model", args.model]
if args.effort:
    argv.extend(["--effort", args.effort])
proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, start_new_session=True)
pid_file.write_text(str(proc.pid), encoding="utf-8")

# Read real process start_time from /proc/<pid>/stat.
stat_text = Path(f"/proc/{proc.pid}/stat").read_text(encoding="utf-8")
fields = stat_text[stat_text.rfind(")") + 2:].split()
start_time = int(fields[19])

with psycopg.connect(db_url, autocommit=True) as conn:
    conn.execute(
        "UPDATE ticket_board.role_runtime_assignments "
        "SET runtime = %s, process_pid = %s, process_start_time = %s, generation = generation + 1 "
        "WHERE role = %s",
        (args.runtime, proc.pid, start_time, args.role),
    )

state_file.write_text(json.dumps({
    "target": target,
    "state": "idle",
    "source": "SessionStart",
    "pid": proc.pid,
    "start_time": start_time,
    "session_id": f"sess-{proc.pid}",
    "updated_at": time.time(),
}), encoding="utf-8")

entry = {
    "action": args.action,
    "project": args.project,
    "config": args.config,
    "role": args.role,
    "runtime": args.runtime,
    "model": args.model,
    "effort": args.effort,
    "new_pid": proc.pid,
}
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\\n")

print(json.dumps({
    "status": "applied",
    "role": args.role,
    "runtime": args.runtime,
    "model": args.model,
    "effort": args.effort,
    "new_pid": proc.pid,
}))
"""


def check(cond: object, detail: object) -> None:
    global CHECKS
    assert cond, detail
    CHECKS += 1


def _spawn_dummy_pane(model: str) -> tuple[subprocess.Popen[Any], int, int]:
    proc = fixture_processes.standin(
        [sys.executable, "-c", "import time; time.sleep(300)", "--model", model],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    info = read_process(proc.pid)
    assert info is not None, f"could not read /proc/{proc.pid}"
    return proc, info.pid, info.start_time


def _write_idle_state(store: PaneHookStateStore, target: str, pid: int, start_time: int) -> Path:
    path = store._target_path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({
            "target": target,
            "state": "idle",
            "source": "SessionStart",
            "pid": pid,
            "start_time": start_time,
            "session_id": f"sess-{pid}",
            "updated_at": time.time(),
        }),
        encoding="utf-8",
    )
    return path


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _wait_for_delivery(delivered_file: Path, ticket_id: str, listener: subprocess.Popen[Any],
                       listener_log: Path, *, switch_log: Path | None = None, admin_url: str = "",
                       timeout: float = 30.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if listener.poll() is not None:
            log_tail = listener_log.read_text(encoding="utf-8", errors="replace")[-3000:]
            raise AssertionError(f"listener exited early ({listener.poll()}) waiting for {ticket_id}:\n{log_tail}")
        if delivered_file.exists():
            text = delivered_file.read_text(encoding="utf-8", errors="replace")
            if ticket_id in text:
                return text
        time.sleep(0.15)
    log_tail = listener_log.read_text(encoding="utf-8", errors="replace")[-3000:]
    sw = switch_log.read_text(encoding="utf-8", errors="replace") if switch_log and switch_log.exists() else "(none)"
    dl = delivered_file.read_text(encoding="utf-8", errors="replace") if delivered_file.exists() else "(none)"
    tr = ""
    if admin_url:
        try:
            with psycopg.connect(admin_url, autocommit=True) as conn:
                rows = conn.execute(
                    "SELECT id, event, busy_reason, detail FROM ticket_board.notification_trace "
                    "WHERE ticket_id = %s ORDER BY id",
                    (ticket_id,),
                ).fetchall()
                tr = "\n".join(str(r) for r in rows)
        except Exception as exc:
            tr = f"trace error: {exc}"
    raise AssertionError(
        f"timed out waiting for delivery of {ticket_id}:\n"
        f"--- switches ---\n{sw}\n--- delivered ---\n{dl}\n--- trace ---\n{tr}\n--- listener log ---\n{log_tail}"
    )


def _write_project_config(cfg_file: Path, model: str, effort: str = "") -> None:
    cfg_file.write_text(
        json.dumps({
            "project": PROJECT,
            "roles": [
                {"role": "director", "cli": ["claude"], "model": "claude-opus-5-6", "effort": "high"},
                {"role": AUTHOR, "cli": ["agy"], "model": model, "effort": effort},
                {"role": "audit", "cli": ["claude"], "model": "claude-opus-5-6", "effort": "high"},
            ],
        }),
        encoding="utf-8",
    )


def run_deployed_listener_scenario(release_root: Path) -> None:
    """Exercise the real `scripts/ticket-board-notify-listener` subprocess from `release_root`."""
    tmp = Path(tempfile.mkdtemp(prefix="syrd1063-deployed."))
    spawned: list[subprocess.Popen[Any]] = []
    listener_proc: subprocess.Popen[Any] | None = None
    pane_pid_file = tmp / "app.pid"
    try:
        # Build a deployed-layout release containing ONLY scripts/ (no repository root).
        rel = tmp / "release"
        shutil.copytree(release_root / "scripts", rel / "scripts")
        switch_path = rel / "scripts" / "provider_fallback_switch.py"
        switch_path.write_text(STANDIN_SWITCH, encoding="utf-8")
        switch_path.chmod(0o755)

        with temporary_cluster(prefix="syrd1063-pg.", shutdown="immediate") as cluster:
            dbname = "syrd1063_deployed"
            admin_url = pull_build(cluster, dbname, "fresh")
            service_url = fixture.conninfo(cluster.socket_dir, cluster.port, dbname, fixture.SERVICE_ROLE)
            listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, dbname, "ticket_board_listener")

            app = fixture.TicketBoardApp(
                cluster.root / "frames", cluster.root / "assets",
                project=PROJECT, ticket_prefix="PGU", database_url=service_url,
            )
            server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
            fixture.TEST_WRITE_TOKEN = server.write_token
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_port}"

            try:
                cfg = pull_document()
                cfg["project"] = PROJECT
                cfg.pop("scheduling", None)
                for role in cfg["roles"]:
                    if role.get("target"):
                        role["target"] = role["target"].replace("cerulean-", f"{PROJECT}-", 1)
                    if role["name"] == AUTHOR:
                        role["runtime"] = "agy"
                        role["ephemeral"] = True
                    elif role["name"] == "audit":
                        role["runtime"] = "claude"
                        role["ephemeral"] = False
                app.apply_workflow(cfg, expected_revision=0, dry_run=False, caller_role="director")

                state_dir = tmp / "pane_state"
                store = PaneHookStateStore(state_dir)
                app_state_file: Path | None = None

                # Start real dummy processes for director, app (gemini-4-neon-high), audit.
                for rname, rrt, rmodel in (
                    ("director", "claude", "claude-opus-5-6"),
                    (AUTHOR, "agy", "gemini-4-neon-high"),
                    ("audit", "claude", "claude-opus-5-6"),
                ):
                    proc, pid, start_time = _spawn_dummy_pane(rmodel)
                    spawned.append(proc)
                    if rname == AUTHOR:
                        pane_pid_file.write_text(str(pid), encoding="utf-8")
                    app.register_runtime_assignment(
                        role=rname, runtime=rrt, target=TARGETS[rname],
                        worktree=str(tmp), session_dir=str(tmp / "sess"),
                        process_pid=pid, process_start_time=start_time, process_uid=os.getuid(),
                        expected_generation=0,
                    )
                    sf = _write_idle_state(store, TARGETS[rname], pid, start_time)
                    if rname == AUTHOR:
                        app_state_file = sf

                assert app_state_file is not None

                # Registry + project config file (saved model: gemini-4-neon-high).
                cfg_file = tmp / f"{PROJECT}-config.json"
                _write_project_config(cfg_file, "gemini-4-neon-high")
                reg_dir = tmp / "registry"
                reg_dir.mkdir()
                (reg_dir / f"{PROJECT}.json").write_text(json.dumps({"config_path": str(cfg_file)}), encoding="utf-8")

                # Shim tmux + directorctl so the real listener process needs no real tmux server.
                shim_dir = tmp / "shim"
                shim_dir.mkdir()
                (shim_dir / "tmux").write_text(
                    "#!/bin/sh\n"
                    "case \"$*\" in\n"
                    "  *'#{pane_pid}'*) cat \"$SYRD_DEPLOYED_PANE_PID_FILE\" ;;\n"
                    "  *'#{cursor_x}'*) printf '0 10 40\\n' ;;\n"
                    "  *capture-pane*) printf '> \\n' ;;\n"
                    "esac\n"
                    "exit 0\n",
                    encoding="utf-8",
                )
                (shim_dir / "tmux").chmod(0o755)
                (shim_dir / "agy").write_text(
                    "#!/bin/sh\n"
                    "printf '%s\\n' '{\"status\":\"SUCCESS\",\"command\":{\"data\":{\"groups\":[{\"name\":\"Gemini\",\"buckets\":[{\"id\":\"gemini\",\"remaining_fraction\":1.0}]}]}}}'\n"
                    "exit 0\n",
                    encoding="utf-8",
                )
                (shim_dir / "agy").chmod(0o755)

                delivered_file = tmp / "delivered.log"
                directorctl = tmp / "directorctl"
                directorctl.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, os, sys, time\n"
                    "from pathlib import Path\n"
                    f"with open({str(delivered_file)!r}, 'a', encoding='utf-8') as fh:\n"
                    "    fh.write(' '.join(sys.argv[1:]) + '\\n')\n"
                    "sf = Path(os.environ['SYRD_DEPLOYED_PANE_STATE_FILE'])\n"
                    "if sf.exists():\n"
                    "    doc = json.loads(sf.read_text(encoding='utf-8'))\n"
                    "    now = time.time()\n"
                    "    doc['state'] = 'idle'\n"
                    "    doc['turn_started_at'] = now\n"
                    "    doc['updated_at'] = now\n"
                    "    sf.write_text(json.dumps(doc), encoding='utf-8')\n",
                    encoding="utf-8",
                )
                directorctl.chmod(0o755)

                switch_log = tmp / "switches.jsonl"
                listener_log = tmp / "listener.log"

                # Start the REAL scripts/ticket-board-notify-listener with -E -s -B (isolated, no repo root on path!).
                listener_env = {
                    **fixture_processes.mark(),
                    "PATH": f"{shim_dir}:/usr/bin:/bin",
                    "HOME": str(tmp),
                    "LANG": "C.UTF-8",
                    "TMPDIR": str(tmp),
                    "PYTHONUNBUFFERED": "1",
                    "TICKET_BOARD_PROJECT": PROJECT,
                    "TICKET_BOARD_PROCESS_AUTHORITY": "1",
                    "TICKET_BOARD_URL": base,
                    "SWITCHYARD_PROJECT_REGISTRY_DIR": str(reg_dir),
                    "SYRD_DEPLOYED_SWITCH_LOG": str(switch_log),
                    "SYRD_DEPLOYED_PANE_PID_FILE": str(pane_pid_file),
                    "SYRD_DEPLOYED_PANE_STATE_FILE": str(app_state_file),
                    "SYRD_DEPLOYED_ADMIN_DB_URL": admin_url,
                    "SYRD_DEPLOYED_ROLE_TARGET": TARGETS[AUTHOR],
                }
                with listener_log.open("wb") as sink:
                    listener_proc = subprocess.Popen(
                        [
                            sys.executable, "-E", "-s", "-B",
                            str(rel / "scripts" / "ticket-board-notify-listener"),
                            "--database", listener_url,
                            "--directorctl", str(directorctl),
                            "--pane-state-dir", str(state_dir),
                            "--poll-seconds", "0.2",
                            "--reconnect-seconds", "10",
                            "--pre-send-recheck-delay-seconds", "0",
                            "--idle-working-timer-sample-delay-seconds", "0",
                            "--board-url", base,
                            "--verbose",
                        ],
                        env=listener_env,
                        cwd=str(rel),
                        stdin=subprocess.DEVNULL,
                        stdout=sink,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )

                director = write_client.TicketBoardWriteClient(
                    base, "director", socket_disabled=True, write_token=server.write_token,
                )
                reader = read_client.TicketBoardReadClient(base)

                # Wait briefly for listener to establish LISTEN.
                time.sleep(0.6)
                check(
                    listener_proc.poll() is None,
                    f"deployed listener process is running:\n{listener_log.read_text(encoding='utf-8', errors='replace')[-2000:]}",
                )

                # 1) Rated ticket (complexity=1) switches agy from gemini-4-neon-high -> gemini-helium-high.
                t1 = director.create_ticket(
                    title="Rated L1 ticket", body="Mechanical change.", state="analysis", assignee="director",
                    complexity=1, complexity_reason="Straightforward.",
                )["ticket"]["id"]
                director.route(t1, state="in_progress", assignee=AUTHOR)
                _wait_for_delivery(delivered_file, t1, listener_proc, listener_log,
                                   switch_log=switch_log, admin_url=admin_url, timeout=15.0)

                inv = _read_jsonl(switch_log)
                check(len(inv) == 1 and inv[0]["model"] == "gemini-helium-high" and inv[0]["role"] == AUTHOR,
                      f"1) rated L1 ticket switched model to gemini-helium-high: {inv}")
                t1_doc = reader.get_ticket(t1)
                t1_applied = (t1_doc.get("complexity") or {}).get("applied") or {}
                check(t1_applied.get("applied") is True and t1_applied.get("model") == "gemini-helium-high",
                      f"1) ticket 1 recorded applied=True on gemini-helium-high: {t1_applied}")
                director.workflow_action(t1, "cancel", {})

                # 2) Unrated ticket switches agy back to the saved model (gemini-4-neon-high).
                t2 = director.create_ticket(
                    title="Unrated ticket 1", body="Back to saved model.", state="analysis", assignee="director",
                )["ticket"]["id"]
                director.route(t2, state="in_progress", assignee=AUTHOR)
                _wait_for_delivery(delivered_file, t2, listener_proc, listener_log,
                                   switch_log=switch_log, admin_url=admin_url, timeout=20.0)

                inv = _read_jsonl(switch_log)
                check(len(inv) == 2 and inv[1]["model"] == "gemini-4-neon-high",
                      f"2) unrated ticket switched back to saved model gemini-4-neon-high: {inv}")
                director.workflow_action(t2, "cancel", {})

                # 3) Change saved model in project config (as `switchyard set-role-runtime` does)
                #    from gemini-4-neon-high to gemini-4-neon-medium WITHOUT restarting the listener!
                _write_project_config(cfg_file, "gemini-4-neon-medium")

                t3 = director.create_ticket(
                    title="Rated L1 after config change", body="Mechanical.", state="analysis", assignee="director",
                    complexity=1, complexity_reason="Straightforward.",
                )["ticket"]["id"]
                director.route(t3, state="in_progress", assignee=AUTHOR)
                _wait_for_delivery(delivered_file, t3, listener_proc, listener_log,
                                   switch_log=switch_log, admin_url=admin_url, timeout=20.0)

                inv = _read_jsonl(switch_log)
                check(len(inv) == 3 and inv[2]["model"] == "gemini-helium-high",
                      f"3a) rated ticket switched to gemini-helium-high: {inv}")
                director.workflow_action(t3, "cancel", {})

                t4 = director.create_ticket(
                    title="Unrated after config change", body="Should use new saved model.", state="analysis",
                    assignee="director",
                )["ticket"]["id"]
                director.route(t4, state="in_progress", assignee=AUTHOR)
                _wait_for_delivery(delivered_file, t4, listener_proc, listener_log,
                                   switch_log=switch_log, admin_url=admin_url, timeout=20.0)

                inv = _read_jsonl(switch_log)
                check(len(inv) == 4 and inv[3]["model"] == "gemini-4-neon-medium",
                      f"3b) unrated ticket respected NEW saved model gemini-4-neon-medium (no restart): {inv}")
                director.workflow_action(t4, "cancel", {})

                # 4) Corrupt/remove saved config -> must NOT substitute a remembered model; leave pane as it is & log why.
                cfg_file.unlink()
                t5 = director.create_ticket(
                    title="Rated ticket with unreadable config", body="Leave pane alone.", state="analysis",
                    assignee="director", complexity=1, complexity_reason="Straightforward.",
                )["ticket"]["id"]
                director.route(t5, state="in_progress", assignee=AUTHOR)
                _wait_for_delivery(delivered_file, t5, listener_proc, listener_log,
                                   switch_log=switch_log, admin_url=admin_url, timeout=20.0)

                inv = _read_jsonl(switch_log)
                check(len(inv) == 4, f"4) unreadable saved model left pane untouched (0 new switches): {inv}")
                log_text = listener_log.read_text(encoding="utf-8", errors="replace")
                check("left pane as it is" in log_text and "cannot read saved model" in log_text,
                      f"4) listener logged why saved model could not be read:\n{log_text[-2000:]}")
                check("No module named 'scripts'" not in log_text,
                      f"listener log never hit No module named 'scripts':\n{log_text[-2000:]}")
            finally:
                server.shutdown()
                server.server_close()
    finally:
        if listener_proc is not None and listener_proc.poll() is None:
            listener_proc.terminate()
            try:
                listener_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                listener_proc.kill()
                listener_proc.wait()
        if pane_pid_file.exists():
            try:
                os.kill(int(pane_pid_file.read_text(encoding="utf-8").strip()), signal.SIGTERM)
            except Exception:
                pass
        for proc in spawned:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    run_deployed_listener_scenario(ROOT)
    print(f"ticket_complexity_deployed_listener_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
