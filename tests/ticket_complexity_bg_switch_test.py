#!/usr/bin/env python3
"""SYRD-1036: real-listener background Popen switch tests (G1, G2, G3) and mutation pins.

Drives the production background switch loop (`complexity_switcher` UNSET: `_launch_switch`
spawns a real child process via `subprocess.Popen` and `reap_switches` collects it) through
the real `TicketBoardNotifyListener`, real `TicketBoardServer`, real Postgres, and real
`PaneHookStateStore` + `Gate`:

* G1: Ephemeral Hermes implementer with configured effort (`agent.reasoning_effort` in
  `HERMES_HOME/config.yaml`, absent from `/proc/<pid>/cmdline`):
  - Unrated ticket -> 0 relaunches, `/new now` + ticket delivered immediately.
  - Rated ticket changing effort -> stand-in helper answers `applied` without changing cmdline ->
    EXACTLY 1 relaunch (never relaunches the same process for the same target), delivered once.
  - Returning to an unrated ticket -> EXACTLY 1 relaunch back to configured effort, delivered once.
  - Ephemeral Copilot implementer with omitted `--model`/`--reasoning-effort` -> 0 relaunches
    on unrated ticket, EXACTLY 1 relaunch on rated ticket.
* G2: Background switch backoff & failure stopping:
  - Transient refusal (`open execution lease(s): 1`) backs off exponentially via the ledger's
    normal backoff (never hammering every 2 s), and succeeds once the refusal clears.
  - Failed relaunch (`status="failed", pane_killed=True`) stops after 1 attempt (never loops
    while holding the lifecycle lock), sends 0 `/clear` or ticket messages to the dead pane,
    and alerts the Director once.
* G3: Failure alert recovery command & post-restart delivery:
  - Alert includes `switchyard restart-role pgu app --while-holding <ticket>`.
  - `role_restart.refusals` on live `role_restart.board_facts` accepts the alert's command
    (and refuses without `--while-holding`).
  - After Director restarts `app` on its configured model (new registered pid/start_time),
    the listener wakes the held notice and delivers `<ticket>` with ZERO additional switch
    attempts (does not restart the failing switch), recording `applied=False`.
* Audit round-2 mutation pins:
  - Pin A (`_own_session_id_if_held`): on a non-pull Claude board, after Audit's raise on
    kick-back, the real background `apply-model` helper receives `--resume-session <own-sid>`.
  - Pin B (`run_usage` shared-session time window) & Pin C (`on_delivered` starting a new
    round on persistent Audit): two rounds on T1 (600, 200 tokens) plus one round on T2
    (1000 tokens) in one shared Audit JSONL produce exactly 600, 200, and 1000 tokens.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

# Hermetic: strip live pane variables before importing board/listener modules.
for _k in [k for k in os.environ if k.startswith(("TICKET_BOARD_", "PGU_", "SWITCHYARD_")) or k in ("TMUX", "TMUX_PANE")]:
    del os.environ[_k]

import psycopg  # noqa: E402
import ticket_context_restore_test as ctx  # noqa: F401, E402
from pull_claim_postgres_test import build as pull_build  # noqa: E402
from pull_pickup_test import Gate, proc_entry  # noqa: E402
from pull_scheduling_policy_test import pull_document  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from ticket_context_restore_test import IDENTITY, TARGETS, Panes, fixture  # noqa: E402
from scripts import role_restart, team_launcher  # noqa: E402
from scripts.ticket_board import (  # noqa: E402
    complexity_session,
    notify_listener as nl_mod,
    read_client,
    write_client,
)
from scripts.ticket_board.notify_listener import PaneHookStateStore, TicketBoardNotifyListener  # noqa: E402
from scripts.ticket_board.peer_identity import SessionIdentity  # noqa: E402
from model_policy_fixture import not_commercial  # noqa: E402
from scripts.ticket_board import model_policy  # noqa: E402

not_commercial("pgu")  # SYRD-1092: its Hermes levels name a local Qwen that no service here serves

CHECKS = 0
AUTHOR = "app"
CLAUDE_POOL = ["claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6", "claude-fable-5-2"]

STANDIN_HELPER = """#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path

log_file = Path(os.environ["SYRD_STANDIN_LOG"])
ctl_file = Path(os.environ["SYRD_STANDIN_CTL"])
ctl = json.loads(ctl_file.read_text(encoding="utf-8"))
delay = float(ctl.get("delay", 0.1))
if delay > 0:
    time.sleep(delay)
hook_write = ctl.get("write_hook_state")
if isinstance(hook_write, dict) and hook_write.get("path"):
    Path(hook_write["path"]).write_text(json.dumps(hook_write["payload"]), encoding="utf-8")
entry = {"ts": time.monotonic(), "argv": sys.argv[1:]}
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\\n")
answer = dict(ctl.get("answer", {"status": "applied"}))
print(json.dumps(answer))
raise SystemExit(0 if answer.get("status") in {"applied", "switched", "restored"} else 1)
"""


def check(cond: object, detail: object) -> None:
    global CHECKS
    assert cond, detail
    CHECKS += 1


def _write_fake_proc(proc_root: Path, pid: int, start_time: int, cmdline: list[str], *, env: dict[str, str] | None = None) -> None:
    proc_entry(proc_root, pid, start_time)
    pdir = proc_root / str(pid)
    (pdir / "cmdline").write_bytes(b"\0".join(w.encode("utf-8") for w in cmdline) + b"\0")
    if env is not None:
        (pdir / "environ").write_bytes(b"\0".join(f"{k}={v}".encode("utf-8") for k, v in env.items()) + b"\0")


def _read_invocations(log_file: Path) -> list[dict[str, Any]]:
    if not log_file.exists():
        return []
    return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]


@contextlib.contextmanager
def _bg_live_board(
    label: str,
    *,
    app_runtime: str,
    app_model: str,
    app_effort: str,
    app_cmdline: list[str],
    app_env: dict[str, str] | None = None,
    requeue_base: float = 1.5,
    requeue_max: float = 6.0,
):
    with temporary_cluster(prefix=f"syrd1036bg-{label}.", shutdown="immediate") as cluster:
        dbname = f"c1036bg_{label}"
        admin = pull_build(cluster, dbname, "fresh")
        tmp = Path(tempfile.mkdtemp(prefix=f"syrd1036bg-{label}."))
        service_url = fixture.conninfo(cluster.socket_dir, cluster.port, dbname, fixture.SERVICE_ROLE)
        listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, dbname, "ticket_board_listener")
        app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets",
            project="pgu", ticket_prefix="PGU", database_url=service_url,
        )
        server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
        fixture.TEST_WRITE_TOKEN = server.write_token
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"

        orig_switch_script = complexity_session.SWITCH_SCRIPT
        orig_session_is_live = nl_mod.session_is_live
        orig_env = {k: os.environ.get(k) for k in ("TICKET_BOARD_PROCESS_AUTHORITY", "TICKET_BOARD_PROJECT",
                                                   "SWITCHYARD_PROJECT_REGISTRY_DIR",
                                                   "SYRD_STANDIN_LOG", "SYRD_STANDIN_CTL")}
        try:
            cfg = pull_document()
            cfg["project"] = "pgu"
            cfg.pop("scheduling", None)
            for role in cfg["roles"]:
                if role.get("target"):
                    role["target"] = role["target"].replace("cerulean-", "pgu-", 1)
                if role["name"] == AUTHOR:
                    role["runtime"] = app_runtime
                    role["ephemeral"] = True
                elif role["name"] == "audit":
                    role["runtime"] = "claude"
                    role["ephemeral"] = False
            app.apply_workflow(cfg, expected_revision=0, dry_run=False, caller_role="director")

            proc_root = tmp / "proc"
            state_dir = tmp / "state"
            role_ids: dict[str, tuple[int, int]] = {}
            app.runtime_process_live = staticmethod(lambda *_a: True)
            for idx, (rname, rrt) in enumerate((("director", "claude"), (AUTHOR, app_runtime), ("audit", "claude"))):
                ident = (IDENTITY[0] + idx, IDENTITY[1])
                role_ids[rname] = ident
                if rname == AUTHOR:
                    _write_fake_proc(proc_root, ident[0], ident[1], app_cmdline, env=app_env)
                else:
                    _write_fake_proc(proc_root, ident[0], ident[1], ["claude", "--model", "claude-opus-5-6", "--effort", "high"])
                app.register_runtime_assignment(
                    role=rname, runtime=rrt, target=TARGETS[rname],
                    worktree=str(tmp), session_dir=str(tmp / "sess"),
                    process_pid=ident[0], process_start_time=ident[1], process_uid=os.getuid(),
                    expected_generation=0,
                )

            live_set = set(role_ids.values())
            nl_mod.session_is_live = lambda s: (s.pid, s.start_time) in live_set or orig_session_is_live(s)

            class _RolePanes(Panes):
                def session_start(self, role: str, session_id: str, source: str, *, identity: tuple | None = None,
                                  cwd: str | None = None, checkout: bool = True) -> None:
                    super().session_start(role, session_id, source, identity=identity or role_ids.get(role),
                                          cwd=cwd, checkout=checkout)

            panes = _RolePanes(state_dir)
            gate = Gate(state_store=PaneHookStateStore(state_dir))
            gate.proc_root = proc_root
            gate.role_targets = dict(TARGETS)
            gate.role_identities = {r: SessionIdentity(*ident) for r, ident in role_ids.items()}
            gate.busy = set()

            panes.session_start(AUTHOR, f"{AUTHOR}-launch", "startup", identity=role_ids[AUTHOR])
            panes.session_start("audit", "audit-persistent-sess", "startup", identity=role_ids["audit"])
            panes.session_start("director", "director-launch", "startup", identity=role_ids["director"])

            helper_path = tmp / "standin_switch.py"
            helper_path.write_text(STANDIN_HELPER, encoding="utf-8")
            helper_path.chmod(0o755)
            log_file = tmp / "invocations.jsonl"
            ctl_file = tmp / "ctl.json"
            ctl_file.write_text(json.dumps({"delay": 0.1, "answer": {"status": "applied"}}), encoding="utf-8")
            cfg_file = tmp / "pgu.json"
            cfg_file.write_text(
                json.dumps({
                    "project": "pgu",
                    "roles": [{"role": AUTHOR, "cli": [app_runtime], "model": app_model, "effort": app_effort}],
                }),
                encoding="utf-8",
            )
            reg_dir = tmp / "registry"
            reg_dir.mkdir(exist_ok=True)
            (reg_dir / "pgu.json").write_text(json.dumps({"config_path": str(cfg_file)}), encoding="utf-8")

            complexity_session.SWITCH_SCRIPT = helper_path
            os.environ["TICKET_BOARD_PROCESS_AUTHORITY"] = "1"
            os.environ["TICKET_BOARD_PROJECT"] = "pgu"
            os.environ["SWITCHYARD_PROJECT_REGISTRY_DIR"] = str(reg_dir)
            os.environ["SYRD_STANDIN_LOG"] = str(log_file)
            os.environ["SYRD_STANDIN_CTL"] = str(ctl_file)

            sent: list[tuple[str, str]] = []

            def send_and_record(target: str, msg: str) -> None:
                sent.append((target, msg))
                panes(target, msg)

            listener = TicketBoardNotifyListener(
                conninfo=listener_url,
                sender=send_and_record,
                activity_gate=gate.is_working,
                target_exists=lambda _t: True,
                submission_witness=lambda *_a: True,
                poll_seconds=0,
                requeue_base_seconds=requeue_base,
                requeue_max_seconds=requeue_max,
                session_clear_settle_seconds=0.0,
                project="pgu",
                logger=logging.getLogger(f"syrd1036bg-{label}"),
            )
            listener.role_targets = dict(TARGETS)
            # Leave complexity_switcher UNSET so the production Popen + reap_switches path runs!
            listener.session_clear.complexity_available_models = list(CLAUDE_POOL)
            listener.session_clear.complexity_configured_lookup = lambda _r: (app_model, app_effort)
            listener.session_clear.boundary = lambda _t: ""  # Hermes ticket boundary closed in test

            director = write_client.TicketBoardWriteClient(base, "director", socket_disabled=True, write_token=server.write_token)
            author_w = write_client.TicketBoardWriteClient(base, AUTHOR, socket_disabled=True, write_token=server.write_token)
            audit_w = write_client.TicketBoardWriteClient(base, "audit", socket_disabled=True, write_token=server.write_token)
            reader = read_client.TicketBoardReadClient(base)

            def tick(n: int = 1, pause: float = 0.0) -> None:
                for _ in range(n):
                    listener.listen_once(max_notifications=listener.delivered_count + 10)
                    if pause > 0:
                        time.sleep(pause)

            def set_ctl(answer: dict[str, Any], delay: float = 0.1, *, write_hook_state: dict[str, Any] | None = None) -> None:
                doc: dict[str, Any] = {"delay": delay, "answer": answer}
                if write_hook_state is not None:
                    doc["write_hook_state"] = write_hook_state
                ctl_file.write_text(json.dumps(doc), encoding="utf-8")

            def register_new_app(new_pid: int, new_start: int, cmdline: list[str], *, env: dict[str, str] | None = None) -> None:
                _write_fake_proc(proc_root, new_pid, new_start, cmdline, env=env)
                live_set.add((new_pid, new_start))
                role_ids[AUTHOR] = (new_pid, new_start)
                cur = app.runtime_assignment(AUTHOR) or {}
                gen = int(cur.get("generation") or 0)
                app.register_runtime_assignment(
                    role=AUTHOR, runtime=app_runtime, target=TARGETS[AUTHOR],
                    worktree=str(tmp), session_dir=str(tmp / "sess"),
                    process_pid=new_pid, process_start_time=new_start, process_uid=os.getuid(),
                    expected_generation=gen,
                )
                panes.session_start(AUTHOR, f"{AUTHOR}-restarted-{new_pid}", "startup", identity=(new_pid, new_start))

            yield SimpleNamespace(
                admin=admin, app=app, server=server, base=base, listener=listener, listener_url=listener_url,
                director=director, author_w=author_w, audit_w=audit_w, reader=reader,
                panes=panes, gate=gate, sent=sent, log_file=log_file, tmp=tmp, proc_root=proc_root,
                role_ids=role_ids, tick=tick, set_ctl=set_ctl, register_new_app=register_new_app,
            )
        finally:
            complexity_session.SWITCH_SCRIPT = orig_switch_script
            nl_mod.session_is_live = orig_session_is_live
            for k, v in orig_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            server.shutdown()
            server.server_close()
            shutil.rmtree(tmp, ignore_errors=True)


def test_g1_hermes_and_copilot_no_relaunch_loop() -> None:
    # 1. Hermes with effort="high" (not in cmdline) -> unrated ticket MUST NOT relaunch,
    #    rated ticket changing effort relaunches ONCE, unrated return relaunches ONCE.
    with _bg_live_board(
        "g1hermes", app_runtime="hermes", app_model="qwen-local", app_effort="high",
        app_cmdline=["hermes", "-m", "qwen-local"],
    ) as env:
        t1 = env.director.create_ticket(
            title="Unrated Hermes task", body="Plain unrated work.", state="analysis", assignee="director",
        )["ticket"]["id"]
        env.director.route(t1, state="in_progress", assignee=AUTHOR)
        env.tick(5, pause=0.05)
        app_msgs = [m for t, m in env.sent if t == TARGETS[AUTHOR]]
        check(len(_read_invocations(env.log_file)) == 0,
              f"G1 Hermes unrated: 0 relaunches expected, got {_read_invocations(env.log_file)}")
        check("/new now" in app_msgs and any(t1 in m for m in app_msgs),
              f"G1 Hermes unrated delivered immediately after /new now: {app_msgs}")

        env.author_w.workflow_action(t1, "submit_to_audit_without_commit", {"reason": "Done."})
        env.audit_w.audit_sign_off(t1, text="Good.", needed_complexity=2, problems=0, review_effort="normal")
        env.director.workflow_action(t1, "mark_done", {})

        # Configure project mapping so level 1 changes Hermes effort from high -> low.
        env.director.set_complexity_config(
            mappings={"hermes": {"1": {"model": "qwen-local", "effort": "low"}}},
            reason="Test Hermes level-1 effort switch.",
        )
        env.set_ctl({"status": "applied", "runtime": "hermes", "model": "qwen-local", "effort": "low"}, delay=0.15)
        env.sent.clear()
        t2 = env.director.create_ticket(
            title="Rated Hermes L1", body="Mechanical change.", state="analysis", assignee="director",
            complexity=1, complexity_reason="Mechanical.",
        )["ticket"]["id"]
        env.director.route(t2, state="in_progress", assignee=AUTHOR)
        # Run listener loop well past the child duration (several seconds / many ticks).
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            env.tick(1, pause=0.08)
        invs = _read_invocations(env.log_file)
        app_msgs2 = [m for t, m in env.sent if t == TARGETS[AUTHOR]]
        check(len(invs) == 1, f"G1 Hermes rated L1: EXACTLY 1 relaunch (no loop), got {len(invs)}: {invs}")
        check(sum(1 for m in app_msgs2 if f"{t2} --" in m) == 1, f"G1 Hermes rated L1 delivered once: {app_msgs2}")

        env.author_w.workflow_action(t2, "submit_to_audit_without_commit", {"reason": "Done."})
        env.audit_w.audit_sign_off(t2, text="Good.", needed_complexity=1, problems=0, review_effort="normal")
        env.director.workflow_action(t2, "mark_done", {})

        # Unrated T3 after L1 switch -> EXACTLY 1 relaunch back to configured effort="high", never loops!
        env.set_ctl({"status": "applied", "runtime": "hermes", "model": "qwen-local", "effort": "high"}, delay=0.15)
        env.sent.clear()
        t3 = env.director.create_ticket(
            title="Unrated Hermes return", body="Return to configured high effort.", state="analysis", assignee="director",
        )["ticket"]["id"]
        env.director.route(t3, state="in_progress", assignee=AUTHOR)
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            env.tick(1, pause=0.08)
        invs3 = _read_invocations(env.log_file)
        app_msgs3 = [m for t, m in env.sent if t == TARGETS[AUTHOR]]
        check(len(invs3) == 2, f"G1 Hermes unrated return: 1 additional relaunch (total 2), got {len(invs3)}")
        check(sum(1 for m in app_msgs3 if f"{t3} --" in m) == 1, f"G1 Hermes unrated return delivered once: {app_msgs3}")

    # 2. Copilot with omitted --model and --reasoning-effort on cmdline.
    with _bg_live_board(
        "g1cop", app_runtime="copilot", app_model="gpt-5.4", app_effort="high",
        app_cmdline=["copilot", "--allow-all"],
    ) as env:
        t1 = env.director.create_ticket(
            title="Unrated Copilot task", body="Plain work.", state="analysis", assignee="director",
        )["ticket"]["id"]
        env.director.route(t1, state="in_progress", assignee=AUTHOR)
        env.tick(5, pause=0.05)
        app_msgs = [m for t, m in env.sent if t == TARGETS[AUTHOR]]
        check(len(_read_invocations(env.log_file)) == 0 and any(t1 in m for m in app_msgs),
              f"G1 Copilot unrated: 0 relaunches and delivered: invs={_read_invocations(env.log_file)}, msgs={app_msgs}")
        env.author_w.workflow_action(t1, "submit_to_audit_without_commit", {"reason": "Done."})
        env.audit_w.audit_sign_off(t1, text="Good.", needed_complexity=2, problems=0, review_effort="normal")
        env.director.workflow_action(t1, "mark_done", {})

        env.director.set_complexity_config(
            mappings={"copilot": {"1": {"model": "gpt-5.4-mini", "effort": "medium"}}},
            reason="Test Copilot level-1 switch.",
        )
        env.set_ctl({"status": "applied", "runtime": "copilot", "model": "gpt-5.4-mini", "effort": "medium"}, delay=0.1)
        env.sent.clear()
        t2 = env.director.create_ticket(
            title="Rated Copilot L1", body="Mechanical.", state="analysis", assignee="director",
            complexity=1, complexity_reason="Mechanical.",
        )["ticket"]["id"]
        env.director.route(t2, state="in_progress", assignee=AUTHOR)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            env.tick(1, pause=0.08)
        invs = _read_invocations(env.log_file)
        app_msgs2 = [m for t, m in env.sent if t == TARGETS[AUTHOR]]
        check(len(invs) == 1 and sum(1 for m in app_msgs2 if f"{t2} --" in m) == 1,
              f"G1 Copilot rated L1: 1 relaunch and 1 delivery: invs={len(invs)}, msgs={app_msgs2}")


def test_g2_and_g3_background_backoff_failure_stop_and_director_recovery() -> None:
    with _bg_live_board(
        "g2g3", app_runtime="claude", app_model="claude-opus-5-6", app_effort="high",
        app_cmdline=["claude", "--model", "claude-opus-5-6", "--effort", "high"],
        requeue_base=1.5, requeue_max=6.0,
    ) as env:
        # G2a: Transient refusal ("open execution lease(s): 1") MUST back off exponentially!
        env.set_ctl(
            {"status": "refused", "transient": True, "pane_killed": False, "detail": "open execution lease(s): 1"},
            delay=0.1,
        )
        t1 = env.director.create_ticket(
            title="Transient refusal backoff L1", body="Mechanical.", state="analysis", assignee="director",
            complexity=1, complexity_reason="Simple change.",
        )["ticket"]["id"]
        env.director.route(t1, state="in_progress", assignee=AUTHOR)
        start = time.monotonic()
        saw_bg_db_backoff = False
        while time.monotonic() - start < 4.8:
            env.tick(1, pause=0.08)
            if not saw_bg_db_backoff and len(_read_invocations(env.log_file)) == 1:
                with psycopg.connect(env.admin, autocommit=True) as aconn:
                    qrow = aconn.execute(
                        "SELECT last_error, extract(epoch FROM (next_attempt_at - clock_timestamp())) "
                        "FROM ticket_board.ticket_notification_queue "
                        "WHERE ticket_id = %s AND target_role = %s AND dead_lettered_at IS NULL "
                        "ORDER BY id DESC LIMIT 1",
                        (t1, AUTHOR),
                    ).fetchone()
                    if qrow:
                        err_s = qrow[0].decode("utf-8") if isinstance(qrow[0], (bytes, bytearray)) else str(qrow[0] or "")
                        if err_s.startswith("complexity_switch_busy:") and float(qrow[1] or 0) > 0.5:
                            saw_bg_db_backoff = True
        invs = _read_invocations(env.log_file)
        check(saw_bg_db_backoff, "G2a background transient refusal set DB next_attempt_at via ledger requeue")
        # With base=1.5s: launch 1 at ~0.0s (done ~0.1s, backoff 1.5s) -> launch 2 at ~1.6s (done ~1.7s, backoff 3.0s)
        # -> launch 3 at ~4.7s (backoff 6.0s). So in 4.8s we MUST have 2..3 launches (NOT ~20!).
        check(2 <= len(invs) <= 3, f"G2a transient refusal backed off (2..3 launches in 4.8s), got {len(invs)}: {invs}")
        gap1 = invs[1]["ts"] - invs[0]["ts"]
        check(gap1 >= 1.3, f"G2a first backoff gap >= 1.3s: {gap1:.2f}s")
        if len(invs) >= 3:
            gap2 = invs[2]["ts"] - invs[1]["ts"]
            check(gap2 >= 2.5, f"G2a second backoff gap grew (>= 2.5s): {gap2:.2f}s")

        # Lease clears -> helper answers applied -> ticket switches cleanly and delivers!
        env.set_ctl({"status": "applied", "runtime": "claude", "model": "claude-haiku-5-5", "effort": "high"}, delay=0.1)
        # Wait out remaining backoff and deliver.
        deadline = time.monotonic() + 7.0
        while time.monotonic() < deadline:
            env.tick(1, pause=0.1)
            if any(t == TARGETS[AUTHOR] and t1 in m for t, m in env.sent):
                break
        check(any(t == TARGETS[AUTHOR] and t1 in m for t, m in env.sent),
              f"G2a ticket delivered after lease cleared: {env.sent}")

        # Complete T1 so T2 enters fresh on Opus.
        env.author_w.workflow_action(t1, "submit_to_audit_without_commit", {"reason": "Done."})
        env.audit_w.audit_sign_off(t1, text="Good.", needed_complexity=1, problems=0, review_effort="normal")
        env.director.workflow_action(t1, "mark_done", {})
        env.register_new_app(IDENTITY[0] + 50, IDENTITY[1] + 50, ["claude", "--model", "claude-opus-5-6", "--effort", "high"])
        env.log_file.write_text("", encoding="utf-8")
        env.sent.clear()

        # G2b + G3: Failed relaunch (pane_killed=True) MUST stop after 1 attempt, alert Director once
        # with `--while-holding <t2>`, pass `role_restart.refusals`, and deliver after Director recovery!
        env.set_ctl(
            {"status": "failed", "pane_killed": True, "replacement": "ended", "detail": "replacement pane did not register"},
            delay=0.1,
        )
        t2 = env.director.create_ticket(
            title="Failed relaunch recovery L1", body="Mechanical.", state="analysis", assignee="director",
            complexity=1, complexity_reason="Simple change.",
        )["ticket"]["id"]
        env.director.route(t2, state="in_progress", assignee=AUTHOR)
        start2 = time.monotonic()
        while time.monotonic() - start2 < 3.5:
            env.tick(1, pause=0.08)

        fail_invs = _read_invocations(env.log_file)
        app_msgs = [m for t, m in env.sent if t == TARGETS[AUTHOR]]
        dir_msgs = [m for t, m in env.sent if t == TARGETS["director"] and "Complexity model switch" in m]
        check(len(fail_invs) == 1, f"G2b failed relaunch stops after EXACTLY 1 attempt, got {len(fail_invs)}: {fail_invs}")
        check(app_msgs == [], f"G2b dead pane received ZERO /clear or ticket sends: {app_msgs}")
        check(len(dir_msgs) == 1, f"G2b Director alerted ONCE: {dir_msgs}")

        alert = dir_msgs[0]
        expected_cmd = f"switchyard restart-role pgu {AUTHOR} --while-holding {t2}"
        check("was ended: nothing is running for" in alert, f"SYRD-1126: it says what is left of the pane: {alert}")
        check(expected_cmd in alert, f"G3 alert includes exact --while-holding command ({expected_cmd!r}): {alert}")

        # G3: Run real `role_restart.board_facts` + `role_restart.refusals` against the live board!
        cfg_stub = SimpleNamespace(project="pgu", board_url=env.base)
        role_stub = SimpleNamespace(role=AUTHOR)
        facts = role_restart.board_facts(cfg_stub, AUTHOR)
        ref_without = role_restart.refusals(role_stub, facts, pane=None, busy=False, while_holding=[])
        check(any(f"--while-holding {t2}" in r for r in ref_without),
              f"G3 without --while-holding IS refused by role_restart.refusals: {ref_without}")
        m_wh = re.search(r"--while-holding\s+([A-Z]+-\d+)", alert)
        check(m_wh is not None and m_wh.group(1) == t2, f"G3 parsed --while-holding from alert: {alert}")
        ref_with = role_restart.refusals(role_stub, facts, pane=None, busy=False, while_holding=[m_wh.group(1)])
        check(ref_with == [], f"G3 alert recovery command accepted by role_restart.refusals: {ref_with}")

        # G3: Director runs `switchyard restart-role` -> new live process registers on configured Opus!
        env.register_new_app(IDENTITY[0] + 99, IDENTITY[1] + 99, ["claude", "--model", "claude-opus-5-6", "--effort", "high"])
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            env.tick(1, pause=0.08)
            if any(t == TARGETS[AUTHOR] and t2 in m for t, m in env.sent):
                break
        fail_invs_after = _read_invocations(env.log_file)
        app_msgs_after = [m for t, m in env.sent if t == TARGETS[AUTHOR]]
        check(len(fail_invs_after) == 1,
              f"G3 restarted pane does NOT retry failing switch (still 1 launch total), got {len(fail_invs_after)}")
        check("/clear" in app_msgs_after and any(t2 in m for m in app_msgs_after),
              f"G3 restarted pane receives /clear and {t2}: {app_msgs_after}")
        t2_doc = env.reader.get_ticket(t2)
        check(t2_doc["complexity"]["applied"]["applied"] is False
              and t2_doc["complexity"]["applied"]["model"] == "claude-opus-5-6",
              f"G3 ticket honestly records complexity applied=False after recovery: {t2_doc['complexity']}")


def test_audit_r2_mutation_pins_resume_and_shared_audit_windows() -> None:
    with _bg_live_board(
        "r2pins", app_runtime="claude", app_model="claude-opus-5-6", app_effort="high",
        app_cmdline=["claude", "--model", "claude-opus-5-6", "--effort", "high"],
        requeue_base=1.0, requeue_max=4.0,
    ) as env:
        # Pin A (`_own_session_id_if_held`): Non-pull Claude board; L1 ticket switches to Haiku
        # (relaunch writes fresh SessionStart with `app-own-sid`), then Audit raises 1 -> 2 (Sonnet)
        # on kick-back -> background `apply-model` helper MUST receive `--resume-session app-own-sid`!
        app_state_path = env.gate.state_store._target_path(TARGETS[AUTHOR])
        app_pid, app_start = env.role_ids[AUTHOR]
        env.set_ctl(
            {"status": "applied", "runtime": "claude", "model": "claude-haiku-5-5", "effort": "high"},
            delay=0.1,
            write_hook_state={
                "path": str(app_state_path),
                "payload": {
                    "target": TARGETS[AUTHOR],
                    "state": "idle",
                    "source": "claude.SessionStart",
                    "updated_at": time.time() + 0.1,
                    "last_session_start": {
                        "session_id": "app-own-sid",
                        "source": "startup",
                        "at": time.time() + 0.1,
                        "pane_pid": app_pid,
                        "pane_start_time": app_start,
                        "checkout": {"cwd": "/work/app"},
                    },
                },
            },
        )
        t1 = env.director.create_ticket(
            title="Pin A + B + C ticket 1", body="Work for resume & audit round window pins.",
            state="analysis", assignee="director", complexity=1, complexity_reason="Starts simple.",
        )["ticket"]["id"]
        env.director.route(t1, state="in_progress", assignee=AUTHOR)
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            env.tick(1, pause=0.08)
            if any(t == TARGETS[AUTHOR] and f"{t1} --" in m for t, m in env.sent):
                break
        check(any(t == TARGETS[AUTHOR] and f"{t1} --" in m for t, m in env.sent), f"Pin A T1 delivered: {env.sent}")

        # Submit T1 to persistent Audit (Round 1) -> on_delivered records Audit round 1!
        env.author_w.workflow_action(t1, "submit_to_audit_without_commit", {"reason": "Round 1 ready."})
        env.tick(3, pause=0.05)

        # Audit kicks back T1 and raises complexity 1 -> 2 (Sonnet)!
        env.set_ctl({"status": "applied", "runtime": "claude", "model": "claude-sonnet-5-6", "effort": "high"}, delay=0.1)
        env.sent.clear()
        env.audit_w.audit_kick_back(
            t1, reason="Needs deeper reasoning.", needed_complexity=2,
            raise_complexity=True, raise_complexity_reason="Raise to level 2.", problems=0, review_effort="normal",
        )
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            env.tick(1, pause=0.08)
            if any(t == TARGETS[AUTHOR] and t1 in m for t, m in env.sent):
                break
        invs = _read_invocations(env.log_file)
        check(len(invs) >= 2, f"Pin A raise triggered second switch: {invs}")
        raise_argv = invs[-1]["argv"]
        check("--resume-session" in raise_argv and "app-own-sid" in raise_argv,
              f"Pin A (`_own_session_id_if_held`): raise helper received --resume-session app-own-sid: {raise_argv}")

        # Resubmit T1 to persistent Audit (Round 2) -> on_delivered MUST start a new round!
        time.sleep(0.05)
        env.author_w.workflow_action(t1, "submit_to_audit_without_commit", {"reason": "Round 2 fixed."})
        env.tick(3, pause=0.05)
        env.audit_w.audit_sign_off(t1, text="Good now.", needed_complexity=2, problems=0, review_effort="normal")
        env.director.workflow_action(t1, "mark_done", {})

        # Create T2 (unrated), submit to persistent Audit (Round 1 on T2)!
        env.set_ctl({"status": "applied", "runtime": "claude", "model": "claude-opus-5-6", "effort": "high"}, delay=0.1)
        t2 = env.director.create_ticket(
            title="Pin B + C ticket 2", body="Second ticket on same persistent Audit.",
            state="analysis", assignee="director",
        )["ticket"]["id"]
        env.director.route(t2, state="in_progress", assignee=AUTHOR)
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            env.tick(1, pause=0.08)
            if any(t == TARGETS[AUTHOR] and t2 in m for t, m in env.sent):
                break
        env.author_w.workflow_action(t2, "submit_to_audit_without_commit", {"reason": "T2 ready."})
        env.tick(3, pause=0.05)

        # Space the three persistent-Audit session rows cleanly by 120 s in DB (avoiding CLEAR_SKEW_SECONDS overlap)
        # and write ONE shared Audit JSONL containing 600, 200, and 1000 tokens in their respective windows!
        t0 = datetime.now(timezone.utc) - timedelta(minutes=10)
        ts_r1 = t0
        ts_r2 = t0 + timedelta(minutes=3)
        ts_t2 = t0 + timedelta(minutes=6)
        with psycopg.connect(env.listener_url, autocommit=True) as lconn:
            audit_rows = lconn.execute(
                "SELECT id, ticket_id FROM ticket_board.ticket_role_sessions WHERE role = 'audit' ORDER BY id"
            ).fetchall()
            check(len(audit_rows) == 3,
                  f"Pin C (`on_delivered` new_round): expected 3 persistent Audit rows (2 for T1 + 1 for T2), got {audit_rows}")
            def _s(v: Any) -> str:
                return v.decode("utf-8") if isinstance(v, (bytes, bytearray)) else str(v)

            check([_s(r[1]) for r in audit_rows] == [t1, t1, t2],
                  f"Pin C persistent Audit row order: {audit_rows}")
            with psycopg.connect(env.admin, autocommit=True) as aconn:
                aconn.execute("UPDATE ticket_board.ticket_role_sessions SET recorded_at = %s, handed_at = %s WHERE id = %s", (ts_r1, ts_r1, audit_rows[0][0]))
                aconn.execute("UPDATE ticket_board.ticket_role_sessions SET recorded_at = %s, handed_at = %s WHERE id = %s", (ts_r2, ts_r2, audit_rows[1][0]))
                aconn.execute("UPDATE ticket_board.ticket_role_sessions SET recorded_at = %s, handed_at = %s WHERE id = %s", (ts_t2, ts_t2, audit_rows[2][0]))

            home = env.tmp / "home"
            proj = home / ".claude" / "projects" / "pgu-proj"
            proj.mkdir(parents=True, exist_ok=True)
            (proj / "audit-persistent-sess.jsonl").write_text(
                "\n".join([
                    json.dumps({
                        "timestamp": (ts_r1 + timedelta(seconds=30)).isoformat(),
                        "message": {"id": "a_r1", "model": "claude-opus-5-6",
                                    "usage": {"input_tokens": 500, "output_tokens": 100}},
                    }),
                    json.dumps({
                        "timestamp": (ts_r2 + timedelta(seconds=30)).isoformat(),
                        "message": {"id": "a_r2", "model": "claude-opus-5-6",
                                    "usage": {"input_tokens": 150, "output_tokens": 50}},
                    }),
                    json.dumps({
                        "timestamp": (ts_t2 + timedelta(seconds=30)).isoformat(),
                        "message": {"id": "a_t2", "model": "claude-opus-5-6",
                                    "usage": {"input_tokens": 800, "output_tokens": 200}},
                    }),
                ]) + "\n",
                encoding="utf-8",
            )
            env.listener._complexity_usage_state["last_run"] = None
            complexity_session.run_usage(env.listener, lconn, now=500.0, home=home)

            usage_rows = lconn.execute(
                "SELECT ticket_id, round, total_tokens FROM ticket_board.ticket_token_usage "
                "WHERE role = 'audit' ORDER BY ticket_id, round"
            ).fetchall()
            got = {(_s(r[0]), int(r[1])): int(r[2]) for r in usage_rows}
            check(got == {(t1, 1): 600, (t1, 2): 200, (t2, 1): 1000},
                  f"Pins B & C (windowed shared Audit across 2 rounds of T1 + T2): expected 600/200/1000, got {got}")


def _real_helper_answer(env: Any, own_model: str, calls: list) -> Any:
    """`switch_role` itself, answering the listener as the helper process would, up to the pane it would touch."""
    from scripts import provider_fallback_switch, role_restart, team_launcher

    role = team_launcher.RoleConfig(
        role=AUTHOR, slot=1, detached=False, tmux_session="pgu-app", target=TARGETS[AUTHOR], workdir=str(env.tmp),
        cli=["hermes"], model=own_model, model_arg="-m", effort="high", yolo=True, extra_args=[], resume_mode="flag",
        resume_flag="", resume_subcommand="", fresh_session_per_ticket=True, live_commands=["hermes"],
        env={"TICKET_BOARD_PROJECT": "pgu"}, unset_env=())
    config = SimpleNamespace(project="pgu", board_url=env.base, run_as_user="", role_state_isolation=False,
                             roles=[role], session_dir=env.tmp / "sessions")
    declared = {"name": AUTHOR, "active": True, "ephemeral": True, "runtime": "hermes", "kind": "implementer"}
    facts = {"declared": declared, "leases": [], "workflow": {"roles": [declared]}, "registration": {}}

    def switch(*, role: str, runtime: str, model: str, effort: str) -> dict[str, Any]:
        with mock.patch.object(role_restart, "board_facts", lambda *a, **k: facts), \
                mock.patch.object(role_restart, "_lock", lambda *a: SimpleNamespace(close=lambda: None)), \
                mock.patch.object(team_launcher, "role_process_runner_for", lambda *a, **k: None), \
                mock.patch.object(team_launcher, "pane_pid_for_role", lambda *a, **k: None), \
                mock.patch.object(role_restart, "launch_preflight", lambda *a, **k: ["past the model check"]):
            answer = provider_fallback_switch.switch_role(
                config, config_path=env.tmp / "pgu.json", role_name=role, action="apply-model", runtime=runtime,
                model=model, effort=effort, pane_state_dir=env.tmp / "state")
        calls.append((model, effort, answer))
        return answer

    return switch


def test_a_level_the_project_may_not_use_never_holds_the_ticket() -> None:
    """SYRD-1092 / SYRD-1180: a stored level naming a model/offer the project may not use is passed over, and nothing
    is restarted -- with the record saying nothing (every project at the upgrade) or yes."""
    own, refused = "anthropic/claude-sonnet-5-6", "nvidia/nemotron-4:free"
    cases = (
        # record, the role's own model, the level's model and effort, whether the listener passes it over itself
        ("unset", None, own, refused, "high", True),
        ("yes", True, own, refused, "high", True),
        # And the helper's own refusal, should the listener ever ask it: it says the pane was not touched.
        ("unset-helper", None, own, refused, "high", False),
        ("yes-helper", True, own, refused, "high", False),
        # A level that changes only the effort of a role whose own model the record now refuses.
        ("yes-own", True, "z-ai/glm-5.3:free", "z-ai/glm-5.3:free", "low", True),
        # A project that is not commercial uses the level (SYRD-1097): the listener has to read this project's record.
        ("no", False, own, refused, "high", True),
    )
    for label, record, own_model, level_model, level_effort, pass_over in cases:
        saved = (model_policy.REGISTRY_DIR, model_policy.TRUSTED_OWNER_UIDS)
        with tempfile.TemporaryDirectory(prefix="syrd1092-bg.") as raw, _bg_live_board(
            f"c1092{label.replace('-', '')}", app_runtime="hermes", app_model=own_model, app_effort="high",
            app_cmdline=["hermes", "-m", own_model],
        ) as env:
            path = Path(raw) / "pgu.json"

            def write(value: bool | None) -> None:
                block = {} if value is None else {"commercial": {"value": value}}
                path.write_text(json.dumps({"slug": "pgu", **block}), encoding="utf-8")
                path.chmod(0o644)

            model_policy.REGISTRY_DIR = Path(raw)
            model_policy.TRUSTED_OWNER_UIDS = frozenset({os.getuid()})
            # SYRD-1200: isolate HOME and configure an allowed Hermes host (as SYRD-1198 did in
            # provider_api_credits_test) so these cases prove the free offer rule, not missing config.
            hermes_dir = Path(raw) / ".hermes"
            hermes_dir.mkdir(parents=True, exist_ok=True)
            (hermes_dir / "config.yaml").write_text("model:\n  provider: ollama-cloud\n", encoding="utf-8")
            prev_home = os.environ.get("HOME")
            os.environ["HOME"] = raw
            try:
                write(False)  # stored while the project could take it
                env.director.set_complexity_config(
                    mappings={"hermes": {"3": {"model": level_model, "effort": level_effort}}}, reason="Level 3.")
                write(record)
                calls: list = []
                env.listener.session_clear.complexity_switcher = _real_helper_answer(env, own_model, calls)
                kept = complexity_session._pass_over_refused_level
                if not pass_over:
                    complexity_session._pass_over_refused_level = lambda _clear, res, **_kwargs: res
                try:
                    ticket = env.director.create_ticket(
                        title="Rated level 3", body="Hard work.", state="analysis", assignee="director",
                        complexity=3, complexity_reason="Hard.",
                    )["ticket"]["id"]
                    env.director.route(ticket, state="in_progress", assignee=AUTHOR)
                    env.tick(8, pause=0.1)
                finally:
                    complexity_session._pass_over_refused_level = kept
                if label == "no":
                    check(calls and calls[0][:2] == (refused, "high")
                          and "past the model check" in calls[0][2]["detail"],
                          f"no: the role is switched to the level's model, which the helper allows: {calls}")
                    continue
                delivered = [m for t, m in env.sent if t == TARGETS[AUTHOR] and f"{ticket} --" in m]
                check(len(delivered) == 1, f"{label}: the ticket reaches the role: {env.sent}; the helper: {calls}")
                director = "\n".join(m for t, m in env.sent if t == TARGETS["director"])
                check("restart-role" not in director, f"{label}: nobody is asked to restart a healthy pane: {director}")
                applied = env.reader.get_ticket(ticket)["complexity"]["applied"]
                check(applied["applied"] is False and applied["model"] == own_model,
                      f"{label}: recorded as run on the role's own model: {applied}")
                if label in ("unset", "yes"):
                    check(calls == [], f"{label}: the level is passed over, so nothing is switched: {calls}")
                    check("free offer" in (applied.get("ignored_reason") or ""),
                          f"{label}: passed over for the free offer rule: {applied}")
                else:
                    answer = calls[0][2] if calls else {}
                    check(len(calls) == 1 and answer["status"] == "refused" and answer["pane_killed"] is False
                          and "free offer" in answer["detail"],
                          f"{label}: the helper's answer: {calls}")
            finally:
                if prev_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = prev_home
                model_policy.REGISTRY_DIR, model_policy.TRUSTED_OWNER_UIDS = saved


def main() -> int:
    test_g1_hermes_and_copilot_no_relaunch_loop()
    test_g2_and_g3_background_backoff_failure_stop_and_director_recovery()
    test_audit_r2_mutation_pins_resume_and_shared_audit_windows()
    test_a_level_the_project_may_not_use_never_holds_the_ticket()
    print(f"ticket_complexity_bg_switch_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
