#!/usr/bin/env python3
"""SYRD-1225: drain post-hand-in notices, read banners, Director warnings, and 2-minute turn interrupt.

Real disposable PostgreSQL board, real TicketBoardServer, real TicketBoardNotifyListener, real PaneActivityGate,
real ticket-board-read / ticket-board-write CLIs, and measured Claude / agy screens.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from tmux_target_fakes import plain_tmux_target

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts"), str(ROOT)]
CHECKS = 0
FIXTURE = json.loads((ROOT / "tests/fixtures/syrd756_interrupt_screens.json").read_text())
TARGETS = {
    "director": "pgu-director:0.0",
    "main": "pgu-main:0.0",
    "app": "pgu-app:0.0",
    "ops": "pgu-ops:0.0",
    "audit": "pgu-audit:0.0",
    "inspector": "pgu-inspector:0.0",
}
RUNTIMES = {
    "director": "claude",
    "main": "claude",
    "app": "claude",
    "ops": "claude",
    "audit": "claude",
    "inspector": "agy",
}


def check(condition: object, detail: object) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


class Pane:
    def __init__(self, role: str, pid: int, runtime: str | None = None) -> None:
        self.role = role
        self.runtime = runtime or RUNTIMES[role]
        self.pid = pid
        self.screen = FIXTURE["screens"][self.runtime]["idle"]
        self.keys: list[str] = []
        self.typed: list[str] = []
        self.escapes = 0
        self.fail_next_send = False

    def busy(self) -> None:
        self.screen = FIXTURE["screens"][self.runtime]["busy"]
        self.escapes = 0

    def idle(self) -> None:
        self.screen = FIXTURE["screens"][self.runtime]["idle"]
        self.escapes = 0

    def press(self, keys: list[str], literal: bool) -> None:
        if self.fail_next_send:
            self.fail_next_send = False
            raise subprocess.CalledProcessError(1, ["tmux", "send-keys"], "", "simulated send-keys failure")
        if literal:
            self.typed.extend(keys)
            return
        self.keys.extend(keys)
        for key in keys:
            if key == "Escape" and self.screen is FIXTURE["screens"][self.runtime]["busy"]:
                self.escapes += 1
                self.screen = FIXTURE["screens"][self.runtime]["interrupted"]
            elif key == "Enter" and self.runtime == "hermes" and self.typed:
                self.screen = FIXTURE["screens"]["hermes"]["after_message"]


def fake_tmux(panes: dict[str, Pane]):
    by_target = {TARGETS[role]: pane for role, pane in panes.items()}

    def tmux(argv, **_kwargs):
        argv = list(argv)
        target = plain_tmux_target(argv[argv.index("-t") + 1]) if "-t" in argv else ""
        pane = by_target.get(target)
        if pane is None:
            raise subprocess.CalledProcessError(1, argv, "", f"can't find pane: {target}")
        if argv[:2] == ["tmux", "capture-pane"]:
            return subprocess.CompletedProcess(argv, 0, "".join(row + "\n" for row in pane.screen["rows"]), "")
        if argv[:2] == ["tmux", "display-message"]:
            fmt = argv[-1]
            if "cursor_x" in fmt:
                x, y = pane.screen["cursor"]
                return subprocess.CompletedProcess(argv, 0, f"{x} {y} {len(pane.screen['rows'])}\n", "")
            if fmt == "#{pane_pid}":
                return subprocess.CompletedProcess(argv, 0, f"{pane.pid}\n", "")
            return subprocess.CompletedProcess(argv, 0, "0\n", "")
        if argv[:2] == ["tmux", "send-keys"]:
            rest = argv[argv.index("-t") + 2:]
            literal = rest[:1] == ["-l"]
            pane.press(rest[1:] if literal else rest, literal)
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected tmux call {argv}")

    def table():
        return [(pane.pid, 1, 50, pane.pid, time.time() - 7200) for pane in panes.values()]

    return tmux, table


def clean_cli_env(base_url: str, write_token: str, role: str) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "TICKET_BOARD_URL": base_url,
        "TICKET_BOARD_WRITE_TOKEN": write_token,
        "TICKET_BOARD_CALLER_ROLE": role,
        "TICKET_BOARD_TICKET_PREFIX": "PGU",
    }
    return env


def run_cli(script: str, args: list[str], env: dict[str, str], *, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [sys.executable, "-B", str(ROOT / "scripts" / script), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    if proc.returncode != 0:
        raise AssertionError(f"{script} {args} exited {proc.returncode}: stdout={proc.stdout!r} stderr={proc.stderr!r}")
    return proc


def scenario(root: Path) -> None:
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    import ticket_board_write_api_test as fixture
    from assigned_implementation_queue_test import build_board, workflow as load_workflow
    from scripts.ticket_board import notify_listener as nl
    from temporary_cluster import temporary_cluster

    with (
        temporary_cluster(prefix="s1225", shutdown="immediate") as cluster,
        tempfile.TemporaryDirectory(prefix="syrd1225.") as state_dir,
    ):
        admin = build_board(fixture, cluster, root, "board")
        app = fixture.TicketBoardApp(
            cluster.root / "frames",
            cluster.root / "assets",
            project="pgu",
            ticket_prefix="PGU",
            database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE),
        )
        write_token = secrets.token_urlsafe(24)
        server = fixture.TicketBoardServer(
            ("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier(), write_token=write_token
        )
        fixture.TEST_WRITE_TOKEN = server.write_token
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        document = load_workflow(root)
        for role in document["roles"]:
            if role["name"] in RUNTIMES:
                role["runtime"] = RUNTIMES[role["name"]]
        app.apply_workflow(document, expected_revision=0, dry_run=False, caller_role="director")

        def sql(statement: str) -> str:
            return fixture.psql(admin, statement).strip()

        store = nl.PaneHookStateStore(Path(state_dir))
        panes = {role: Pane(role, 6000 + 10 * i) for i, role in enumerate(TARGETS)}
        tmux, table = fake_tmux(panes)
        for role, target in TARGETS.items():
            store.write(target, "idle", source=f"{RUNTIMES[role]}.Stop", now=time.time() - 3600)
        sends: list[tuple[str, str]] = []

        def sender(target: str, message: str) -> dict:
            sends.append((target, message))
            store.write(target, "busy", source="claude.UserPromptSubmit")
            store.write(target, "idle", source="claude.Stop")
            return {}

        def new_gate(runtimes: dict[str, str] | None = None):
            gate = nl.PaneActivityGate(
                state_store=store,
                cursor_position_runner=tmux,
                capture_pane_runner=tmux,
                pane_pid_runner=tmux,
                process_table_reader=table,
                sleeper=lambda _s: None,
                director_startup_hold_seconds=0,
                role_runtimes=dict(runtimes or RUNTIMES),
            )
            gate.proc_root = Path(state_dir) / "proc"
            return gate

        process = {"gate": new_gate()}

        def run_pass(fresh: bool = False, runtimes: dict[str, str] | None = None) -> None:
            if fresh or runtimes is not None:
                process["gate"] = new_gate(runtimes)
            listener = nl.TicketBoardNotifyListener(
                conninfo=listener_url,
                project="pgu",
                sender=sender,
                activity_gate=process["gate"].is_working,
                target_exists=lambda target: target in TARGETS.values(),
                poll_seconds=0,
                submission_confirm_seconds=0.3,
                submission_poll_seconds=0.05,
            )
            listener.delivery_submitter = lambda _target: None
            listener._wait_for_notification = lambda _conn: False
            listener.listen_once(max_notifications=listener.delivered_count + 20)

        def sent_to(role: str) -> list[str]:
            return [msg for target, msg in sends if target == TARGETS[role]]

        def seed(tid: str, state: str, assignee: str) -> None:
            fixture.seed_postgres_ticket(
                admin, tid, title=tid, state=state, assignee=assignee, commit_exempt=True,
            )

        def post(path: str, payload: dict, caller: str) -> dict:
            return fixture.post_json(base, path, payload, caller=caller)

        # ------------------------------------------------------------------
        # 1. No drain: nothing changes
        # ------------------------------------------------------------------
        seed("PGU-1", "in_progress", "main")
        seed("PGU-2", "analysis", "unassigned")
        t0 = time.time() - 300
        store.write(TARGETS["main"], "busy", source="claude.UserPromptSubmit", now=t0)
        panes["main"].busy()
        res_no_drain = post("/api/tickets/PGU-1/actions/submit_to_audit_without_commit", {"reason": "no drain"}, "main")
        check("work_pause_notice" not in res_no_drain, f"no drain: no pause notice on hand-in: {res_no_drain}")
        sql("UPDATE ticket_board.role_last_handin SET handed_in_at = now() - interval '180 seconds' WHERE role = 'main';")
        run_pass()
        check(panes["main"].keys == [], f"no drain: busy pane after hand-in is not interrupted: {panes['main'].keys}")
        check(not any("drain" in m.lower() for m in sent_to("director")), "no drain: no drain-interrupt notice to Director")
        route_no_drain = post("/api/tickets/PGU-2/actions/route", {"state": "in_progress", "assignee": "app"}, "director")
        check("work_pause_notice" not in route_no_drain, f"no drain: no pause notice on Director route: {route_no_drain}")
        read_q_clean = run_cli("ticket-board-read", ["queue", "main"], clean_cli_env(base, write_token, "main"))
        check("WORK PAUSED" not in read_q_clean.stdout, f"no drain: queue has no pause banner: {read_q_clean.stdout}")
        store.write(TARGETS["main"], "idle", source="claude.Stop")
        panes["main"].idle()
        # Cancel PGU-1 and PGU-2 so main and app have clean serial slots for section 2/3
        post("/api/tickets/PGU-1/actions/force_move", {"state": "cancelled", "assignee": "unassigned", "suppress_notification": True}, "director")
        post("/api/tickets/PGU-2/actions/force_move", {"state": "cancelled", "assignee": "unassigned", "suppress_notification": True}, "director")
        # Drain any baseline notifications
        run_pass()
        sends.clear()

        # ------------------------------------------------------------------
        # 2. Drain: read banners, write answers (non-Director hand-in & Director route/assign/unblock)
        # ------------------------------------------------------------------
        seed("PGU-10", "in_progress", "main")
        seed("PGU-11", "audit", "audit")
        seed("PGU-12", "in_progress", "app")
        seed("PGU-13", "in_progress", "ops")
        seed("PGU-14", "analysis", "unassigned")
        seed("PGU-15", "in_progress", "ops")
        post("/api/tickets/PGU-15/actions/set_blockers", {"blocked_by": ["PGU-13"], "blocked_reason": "wait"}, "director")
        # Drain notifications from seeding before pausing
        run_pass()
        sends.clear()

        post("/api/tickets/actions/pause_work", {"mode": "drain", "reason": "reboot prep"}, "director")

        # ticket-board-read queue & mine show WORK PAUSED at the top
        q_out = run_cli("ticket-board-read", ["queue", "main"], clean_cli_env(base, write_token, "main")).stdout
        m_out = run_cli("ticket-board-read", ["mine"], clean_cli_env(base, write_token, "director")).stdout
        check(q_out.startswith("WORK PAUSED -- DRAIN"), f"queue starts with pause banner: {q_out[:200]}")
        check(m_out.startswith("WORK PAUSED -- DRAIN"), f"mine starts with pause banner: {m_out[:200]}")

        # Director routes, reassigns, unblocks: warned in answer, NOT refused
        r_route = post("/api/tickets/PGU-14/actions/route", {"state": "in_progress", "assignee": "ops"}, "director")
        check("WORK PAUSED" in r_route.get("work_pause_notice", ""), f"Director route warned: {r_route}")
        r_reassign = post("/api/tickets/PGU-14/actions/reassign", {"assignee": "app", "reason": "move to app"}, "director")
        check("WORK PAUSED" in r_reassign.get("work_pause_notice", ""), f"Director reassign warned: {r_reassign}")
        r_unblock = run_cli(
            "ticket-board-write",
            ["set-blockers", "PGU-15", "--clear"],
            clean_cli_env(base, write_token, "director"),
        )
        check("WORK PAUSED" in r_unblock.stderr, f"Director unblock warned on stderr: {r_unblock.stderr}")
        check(json.loads(r_unblock.stdout)["id"] == "PGU-15", "Director unblock succeeded and printed valid ticket JSON")

        # ------------------------------------------------------------------
        # 3. Real listener: implementer (main), Audit (audit), self-ending (app), unfinished own ticket (ops)
        # ------------------------------------------------------------------
        turn_start = time.time() - 300
        for role in ("main", "audit", "app", "ops"):
            store.write(TARGETS[role], "busy", source="claude.UserPromptSubmit", now=turn_start)
            panes[role].busy()
        # ops had an old hand-in from an EARLIER turn (before turn_start) -- must NOT trigger!
        sql("INSERT INTO ticket_board.role_last_handin (role, ticket_id, action, handed_in_at) "
            "VALUES ('ops', 'PGU-1', 'submit_to_audit', now() - interval '600 seconds') "
            "ON CONFLICT (role) DO UPDATE SET handed_in_at = EXCLUDED.handed_in_at;")

        # main hands in PGU-10 via CLI during drain
        sub_main = run_cli(
            "ticket-board-write",
            ["submit-to-audit-without-commit", "PGU-10", "--reason", "-"],
            clean_cli_env(base, write_token, "main"),
            stdin_text="done during drain",
        )
        check("WORK PAUSED" in sub_main.stderr and "end this turn" in sub_main.stderr and "start nothing new" in sub_main.stderr,
              f"implementer hand-in warned on stderr: {sub_main.stderr}")

        # audit signs off PGU-11 via HTTP during drain
        sub_audit = post(
            "/api/tickets/PGU-11/actions/audit_sign_off",
            {"text": "looks good", "problems": 0, "review_effort": "normal", "needed_complexity": 1},
            "audit",
        )
        check("WORK PAUSED" in sub_audit.get("work_pause_notice", "") and "end this turn" in sub_audit["work_pause_notice"],
              f"Audit sign-off warned in answer: {sub_audit}")

        # app hands in PGU-12 during drain, then ends its turn by itself BEFORE 2 minutes
        sub_app = post("/api/tickets/PGU-12/actions/submit_to_audit_without_commit", {"reason": "app done"}, "app")
        check("WORK PAUSED" in sub_app.get("work_pause_notice", ""), f"app hand-in warned: {sub_app}")

        # Before 2 minutes (hand-ins just happened): nobody interrupted
        run_pass()
        for role in ("main", "audit", "app", "ops"):
            check(panes[role].keys == [], f"before 2m: {role} not interrupted: {panes[role].keys}")
        check(not any("interrupted" in m for m in sent_to("director")), "before 2m: no Director interrupt line")

        # app ends its turn by itself before 2 minutes
        store.write(TARGETS["app"], "idle", source="claude.Stop")
        panes["app"].idle()

        # Advance timestamps past 2 minutes for main, audit, app and pause.began_at
        sql("UPDATE ticket_board.work_pauses SET began_at = now() - interval '200 seconds' WHERE ended_at IS NULL;")
        sql("UPDATE ticket_board.role_last_handin SET handed_in_at = now() - interval '130 seconds' "
            "WHERE role IN ('main', 'audit', 'app');")

        # Listener pass: main and audit interrupted ONCE; app (ended by itself) and ops (unfinished own ticket) left alone
        run_pass()
        check(panes["main"].keys == ["Escape"], f"main interrupted once after 2m: {panes['main'].keys}")
        check(panes["audit"].keys == ["Escape"], f"audit interrupted once after 2m: {panes['audit'].keys}")
        check(panes["app"].keys == [], f"app ended by itself before 2m: no interrupt: {panes['app'].keys}")
        check(panes["ops"].keys == [], f"ops still on own unfinished ticket: left alone: {panes['ops'].keys}")

        # Second pass settles interrupted panes and delivers Director lines; restarted listener does NOT re-interrupt
        run_pass(fresh=True)
        check(panes["main"].keys == ["Escape"], f"after listener restart: main not interrupted twice: {panes['main'].keys}")
        check(panes["audit"].keys == ["Escape"], f"after listener restart: audit not interrupted twice: {panes['audit'].keys}")
        check(store.read(TARGETS["main"]).state == "idle", "main settled idle after interrupt")
        check(store.read(TARGETS["audit"]).state == "idle", "audit settled idle after interrupt")

        dir_interrupts = [m for m in sent_to("director") if "still running 2m after handing in" in m]
        main_dir = [m for m in dir_interrupts if "main's claude turn" in m and "PGU-10" in m]
        audit_dir = [m for m in dir_interrupts if "audit's claude turn" in m and "PGU-11" in m]
        app_dir = [m for m in dir_interrupts if "app" in m]
        check(len(main_dir) == 1, f"Director got exactly one line for main: {dir_interrupts}")
        check(len(audit_dir) == 1, f"Director got exactly one line for audit: {dir_interrupts}")
        check(len(app_dir) == 0, f"Director got no line for self-ending app: {dir_interrupts}")

        # Resume: main and audit each get ONE resume notice to carry on with their queue; app gets NONE
        sends.clear()
        post("/api/tickets/actions/resume_work", {"reason": "back"}, "director")
        run_pass()
        main_resumes = [m for m in sent_to("main") if "WORK RESUMED" in m]
        audit_resumes = [m for m in sent_to("audit") if "WORK RESUMED" in m]
        app_resumes = [m for m in sent_to("app") if "WORK RESUMED" in m]
        check(len(main_resumes) == 1 and "Carry on with your queue" in main_resumes[0],
              f"main got one queue resume notice: {main_resumes}")
        check(len(audit_resumes) == 1 and "Carry on with your queue" in audit_resumes[0],
              f"audit got one queue resume notice: {audit_resumes}")
        check(len(app_resumes) == 0, f"app ended by itself before 2m: no resume notice: {app_resumes}")

        # Finish ops's turn and cancel PGU-10 so main's serial slot is free for PGU-20
        store.write(TARGETS["ops"], "idle", source="claude.Stop")
        panes["ops"].idle()
        post("/api/tickets/PGU-10/actions/force_move", {"state": "cancelled", "assignee": "unassigned", "suppress_notification": True}, "director")
        sends.clear()

        # ------------------------------------------------------------------
        # 4. Fallback pane (agy) with REAL PreInvocation/PostInvocation sequence + pre-drain hand-in within 2m
        # ------------------------------------------------------------------
        # First verify the real hook script keeps turn_started_at stable across PreInvocation/PostInvocation until Stop.
        hook_state_dir = Path(state_dir) / "hook-agy"
        hook_session_dir = Path(state_dir) / "hook-agy-sessions"
        hook_target = "pgu-agyhook:0.0"

        def run_agy_hook(state_arg: str, source_arg: str) -> dict:
            proc = subprocess.run(
                [sys.executable, "-B", str(ROOT / "scripts/ticket-board-pane-idle-hook"),
                 state_arg, "--target", hook_target, "--source", source_arg,
                 "--state-dir", str(hook_state_dir), "--session-dir", str(hook_session_dir)],
                input="{}",
                capture_output=True,
                text=True,
                timeout=15,
            )
            check(proc.returncode == 0, f"agy hook {source_arg} exited {proc.returncode}: {proc.stderr}")
            return json.loads((hook_state_dir / "pgu-agyhook_0.0.json").read_text(encoding="utf-8"))

        run_agy_hook("idle", "gemini.SessionStart")
        first_pre = run_agy_hook("busy", "gemini.PreInvocation")
        t_first = first_pre["agy_turn_started_at"]
        check(isinstance(t_first, float) and first_pre["turn_started_at"] == t_first,
              f"agy first PreInvocation set turn_started_at and agy_turn_started_at: {first_pre}")
        time.sleep(0.02)
        run_agy_hook("idle", "gemini.PostInvocation")
        second_pre = run_agy_hook("busy", "gemini.PreInvocation")
        check(second_pre["agy_turn_started_at"] == t_first,
              f"agy PostInvocation->PreInvocation kept agy_turn_started_at: {second_pre['agy_turn_started_at']} vs {t_first}")
        check(second_pre["turn_started_at"] > t_first,
              f"agy PostInvocation->PreInvocation still advanced turn_started_at for deliveries/quota: {second_pre['turn_started_at']} vs {t_first}")
        # After Esc (no PostInvocation/Stop hook), next prompt writes PreInvocation directly after PreInvocation:
        # BOTH agy_turn_started_at and turn_started_at must advance (new turn).
        time.sleep(0.02)
        after_esc_pre = run_agy_hook("busy", "gemini.PreInvocation")
        check(after_esc_pre["agy_turn_started_at"] > second_pre["turn_started_at"]
              and after_esc_pre["turn_started_at"] == after_esc_pre["agy_turn_started_at"],
              f"agy PreInvocation directly after PreInvocation (after Esc) started new turn: {after_esc_pre}")
        run_agy_hook("idle", "gemini.PostInvocation")
        run_agy_hook("idle", "gemini.Stop")
        time.sleep(0.02)
        next_turn_pre = run_agy_hook("busy", "gemini.PreInvocation")
        check(next_turn_pre["agy_turn_started_at"] > after_esc_pre["agy_turn_started_at"],
              f"agy PreInvocation after Stop started new turn: {next_turn_pre['agy_turn_started_at']}")

        seed("PGU-20", "in_progress", "main")
        # Switch main to fallback runtime agy
        panes["main"] = Pane("main", 6100, runtime="agy")
        tmux, table = fake_tmux(panes)
        agy_runtimes = {**RUNTIMES, "main": "agy"}
        turn_agy = time.time() - 300
        store.write(TARGETS["main"], "idle", source="gemini.SessionStart", now=turn_agy - 10)
        store.write(TARGETS["main"], "busy", source="gemini.PreInvocation", now=turn_agy)
        panes["main"].busy()

        # main (on agy) hands in PGU-20 90s BEFORE the drain begins (near the 120s pre-drain limit on the inside)
        post("/api/tickets/PGU-20/actions/submit_to_audit_without_commit", {"reason": "agy pre-drain"}, "main")
        # Simulate real agy model calls AFTER the hand-in: PostInvocation -> PreInvocation twice
        store.write(TARGETS["main"], "idle", source="gemini.PostInvocation", now=turn_agy + 200)
        store.write(TARGETS["main"], "busy", source="gemini.PreInvocation", now=turn_agy + 201)
        store.write(TARGETS["main"], "idle", source="gemini.PostInvocation", now=turn_agy + 210)
        store.write(TARGETS["main"], "busy", source="gemini.PreInvocation", now=turn_agy + 211)
        raw_agy = json.loads(store._target_path(TARGETS["main"]).read_text(encoding="utf-8"))
        check(raw_agy.get("agy_turn_started_at") == turn_agy and raw_agy.get("turn_started_at") == turn_agy + 211,
              f"agy multi-call turn kept agy_turn_started_at and advanced turn_started_at: {raw_agy}")
        sql("UPDATE ticket_board.role_last_handin SET handed_in_at = now() - interval '150 seconds' WHERE role = 'main';")

        # Drain begins 60 seconds ago (hand-in was 90s before drain; 60s < 120s from drain start)
        post("/api/tickets/actions/pause_work", {"mode": "drain", "reason": "agy drain"}, "director")
        sql("UPDATE ticket_board.work_pauses SET began_at = now() - interval '60 seconds' WHERE ended_at IS NULL;")
        run_pass(fresh=True, runtimes=agy_runtimes)
        check(panes["main"].keys == [],
              f"pre-drain hand-in counted from drain start (60s < 120s): not interrupted yet: {panes['main'].keys}")

        # Now drain has been running for 130 seconds (>= 120s from drain start; hand-in was 90s before drain)
        sql("UPDATE ticket_board.work_pauses SET began_at = now() - interval '130 seconds' WHERE ended_at IS NULL;")
        sql("UPDATE ticket_board.role_last_handin SET handed_in_at = now() - interval '220 seconds' WHERE role = 'main';")
        run_pass(fresh=True, runtimes=agy_runtimes)
        check(panes["main"].keys == ["Escape"], f"agy fallback pane interrupted once: {panes['main'].keys}")
        check(store.read(TARGETS["main"]).state == "idle", "agy fallback pane settled idle after interrupt")
        # Even if another PostInvocation -> PreInvocation arrived before settle on the same turn, agy_turn_started_at
        # stays turn_agy and a second pass does NOT interrupt agy twice.
        store.write(TARGETS["main"], "busy", source="gemini.PreInvocation", now=turn_agy)
        store.write(TARGETS["main"], "idle", source="gemini.PostInvocation", now=turn_agy + 220)
        store.write(TARGETS["main"], "busy", source="gemini.PreInvocation", now=time.time())
        raw_agy2 = json.loads(store._target_path(TARGETS["main"]).read_text(encoding="utf-8"))
        check(raw_agy2.get("agy_turn_started_at") == turn_agy,
              f"agy PostInvocation->PreInvocation keeps the same agy_turn_started_at: {raw_agy2}")
        run_pass(fresh=True, runtimes=agy_runtimes)
        check(panes["main"].keys == ["Escape"], f"agy fallback pane not interrupted twice: {panes['main'].keys}")
        store.write(TARGETS["main"], "idle", source="listener.work_pause_interrupt")
        agy_dir = [m for m in sent_to("director") if "main's agy turn" in m and "PGU-20" in m]
        check(len(agy_dir) == 1, f"Director got one line for agy fallback pane: {sent_to('director')}")

        # User's own prompt after Esc during drain on agy must be left alone (PreInvocation directly after PreInvocation)
        panes["main"].keys.clear()
        panes["main"].busy()
        store.write(TARGETS["main"], "busy", source="gemini.PreInvocation", now=turn_agy + 1)
        store.write(TARGETS["main"], "busy", source="gemini.PreInvocation", now=time.time() - 5)  # User prompt after Esc
        run_pass(fresh=True, runtimes=agy_runtimes)
        check(panes["main"].keys == [], f"agy User prompt after Esc during drain left alone: {panes['main'].keys}")
        store.write(TARGETS["main"], "idle", source="gemini.Stop")
        panes["main"].idle()

        sends.clear()
        post("/api/tickets/actions/resume_work", {"reason": "done"}, "director")
        run_pass(fresh=True, runtimes=agy_runtimes)
        agy_resumes = [m for m in sent_to("main") if "WORK RESUMED" in m]
        check(len(agy_resumes) == 1 and "Carry on with your queue" in agy_resumes[0],
              f"agy fallback pane got one queue resume notice: {agy_resumes}")

        # Delivery witness on agy after Esc: turn_started_at advances so a new prompt confirms delivery
        store.write(TARGETS["main"], "busy", source="gemini.PreInvocation", now=time.time() - 60)
        sent_at = time.time() - 2
        store.write(TARGETS["main"], "busy", source="gemini.PreInvocation", now=time.time())
        check(store.read(TARGETS["main"]).turn_started_at > sent_at,
              "agy delivery after Esc: PreInvocation advances turn_started_at past sent_at")
        store.write(TARGETS["main"], "idle", source="gemini.Stop")

        # ------------------------------------------------------------------
        # 5. Pre-drain hand-in outside 2m window: role on own unfinished ticket left alone (main & audit)
        # ------------------------------------------------------------------
        post("/api/tickets/PGU-20/actions/force_move", {"state": "cancelled", "assignee": "unassigned", "suppress_notification": True}, "director")
        seed("PGU-30", "done", "unassigned")
        seed("PGU-60", "done", "unassigned")
        seed("PGU-31", "in_progress", "main")
        seed("PGU-32", "audit", "audit")
        panes["main"] = Pane("main", 6200, runtime="claude")
        panes["audit"] = Pane("audit", 6210, runtime="claude")
        tmux, table = fake_tmux(panes)
        old_turn = time.time() - 14400  # 4 hours ago
        store.write(TARGETS["main"], "busy", source="claude.UserPromptSubmit", now=old_turn)
        store.write(TARGETS["audit"], "busy", source="claude.UserPromptSubmit", now=old_turn)
        panes["main"].busy()
        panes["audit"].busy()
        # Both handed in earlier tickets > 2 minutes before the drain began (3 hours ago and 180s before drain)
        sql("INSERT INTO ticket_board.role_last_handin (role, ticket_id, action, handed_in_at) "
            "VALUES ('main', 'PGU-30', 'submit_to_audit', now() - interval '3 hours'), "
            "       ('audit', 'PGU-60', 'audit_sign_off', now() - interval '310 seconds') "
            "ON CONFLICT (role) DO UPDATE SET ticket_id = EXCLUDED.ticket_id, handed_in_at = EXCLUDED.handed_in_at;")
        post("/api/tickets/actions/pause_work", {"mode": "drain", "reason": "own ticket check"}, "director")
        sql("UPDATE ticket_board.work_pauses SET began_at = now() - interval '130 seconds' WHERE ended_at IS NULL;")
        sends.clear()
        run_pass(fresh=True)
        check(panes["main"].keys == [], f"main on own ticket after 3h-old hand-in left alone: {panes['main'].keys}")
        check(panes["audit"].keys == [], f"audit on own ticket after 180s-before-drain hand-in left alone: {panes['audit'].keys}")
        check(not any("still running 2m" in m for m in sent_to("director")),
              f"no Director interrupt line for pre-window hand-ins: {sent_to('director')}")
        post("/api/tickets/actions/resume_work", {"reason": "done"}, "director")
        store.write(TARGETS["main"], "idle", source="claude.Stop")
        store.write(TARGETS["audit"], "idle", source="claude.Stop")
        panes["main"].idle()
        panes["audit"].idle()

        # ------------------------------------------------------------------
        # 6. Hermes pane in drain: interrupted cleanly with drain message when busy, never recorded when not
        # ------------------------------------------------------------------
        panes["ops"] = Pane("ops", 6300, runtime="hermes")
        tmux, table = fake_tmux(panes)
        hermes_runtimes = {**RUNTIMES, "ops": "hermes"}
        turn_hermes = time.time() - 300
        store.write(TARGETS["ops"], "busy", source="hermes.pre_llm_call", now=turn_hermes)
        panes["ops"].idle()  # screen does NOT show msg=interrupt yet
        sql("INSERT INTO ticket_board.role_last_handin (role, ticket_id, action, handed_in_at) "
            "VALUES ('ops', 'PGU-13', 'submit_to_audit', now() - interval '130 seconds') "
            "ON CONFLICT (role) DO UPDATE SET ticket_id = EXCLUDED.ticket_id, handed_in_at = EXCLUDED.handed_in_at;")
        post("/api/tickets/actions/pause_work", {"mode": "drain", "reason": "hermes drain"}, "director")
        sql("UPDATE ticket_board.work_pauses SET began_at = now() - interval '200 seconds' WHERE ended_at IS NULL;")
        sends.clear()
        run_pass(fresh=True, runtimes=hermes_runtimes)
        check(panes["ops"].typed == [] and panes["ops"].keys == [],
              f"Hermes without msg=interrupt not typed: typed={panes['ops'].typed} keys={panes['ops'].keys}")
        check(sql("SELECT count(*) FROM ticket_board.work_pause_roles WHERE role = 'ops' AND pause_id = "
                  "(SELECT id FROM ticket_board.work_pauses WHERE ended_at IS NULL);") == "0",
              "Hermes without msg=interrupt must NOT be recorded as interrupted")

        # Now Hermes is genuinely busy (screen shows msg=interrupt)
        panes["ops"].busy()
        run_pass(fresh=True, runtimes=hermes_runtimes)
        check(len(panes["ops"].typed) == 1 and "Work is paused (drain)" in panes["ops"].typed[0]
              and panes["ops"].keys == ["Enter"],
              f"Hermes interrupted with drain message + Enter: typed={panes['ops'].typed} keys={panes['ops'].keys}")
        run_pass(fresh=True, runtimes=hermes_runtimes)
        hermes_dir = [m for m in sent_to("director") if "ops's hermes turn" in m and "PGU-13" in m]
        check(len(hermes_dir) == 1, f"Director got one line for Hermes drain interrupt: {sent_to('director')}")
        # Hermes finishes answering the drain interrupt message and goes idle before resume
        store.write(TARGETS["ops"], "idle", source="hermes.post_llm_call")
        panes["ops"].idle()
        sends.clear()
        post("/api/tickets/actions/resume_work", {"reason": "back"}, "director")
        run_pass(fresh=True, runtimes=hermes_runtimes)
        hermes_resumes = [m for m in sent_to("ops") if "WORK RESUMED" in m]
        check(len(hermes_resumes) == 1 and "Carry on with your queue" in hermes_resumes[0]
              and "from where you recorded" not in hermes_resumes[0],
              f"Hermes got queue resume notice (not stop resume notice): {hermes_resumes}")

        # ------------------------------------------------------------------
        # 7. Atomic Director notice: queued even if send-keys fails after note_work_pause_interrupt
        # ------------------------------------------------------------------
        turn_fail = time.time() - 300
        store.write(TARGETS["main"], "busy", source="claude.UserPromptSubmit", now=turn_fail)
        panes["main"].busy()
        panes["main"].fail_next_send = True
        sql("INSERT INTO ticket_board.role_last_handin (role, ticket_id, action, handed_in_at) "
            "VALUES ('main', 'PGU-31', 'submit_to_audit', now() - interval '130 seconds') "
            "ON CONFLICT (role) DO UPDATE SET ticket_id = EXCLUDED.ticket_id, handed_in_at = EXCLUDED.handed_in_at;")
        post("/api/tickets/actions/pause_work", {"mode": "drain", "reason": "atomic check"}, "director")
        sql("UPDATE ticket_board.work_pauses SET began_at = now() - interval '200 seconds' WHERE ended_at IS NULL;")
        sends.clear()
        run_pass(fresh=True)  # send-keys raises inside _role, caught per-role
        run_pass(fresh=True)  # fresh listener delivers the atomically queued Director line
        fail_dir = [m for m in sent_to("director") if "main's claude turn" in m and "PGU-31" in m]
        check(len(fail_dir) == 1, f"Director line delivered even after send-keys failure: {sent_to('director')}")
        post("/api/tickets/actions/resume_work", {"reason": "done"}, "director")

        server.shutdown()
        server.server_close()


def main() -> int:
    scenario(ROOT)
    print(f"{CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
