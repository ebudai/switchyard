#!/usr/bin/env python3
"""SYRD-1089: a fresh Claude pane gets its notice although its screen moves, and what still holds one is named.

On 2026-12-23 every Claude role started fresh for its next ticket waited about two minutes for the notice: Claude Code
drew falling snow over the empty prompt, and the gate took the moving screen for work. The screens are the real CLI's
(tests/fixtures/syrd1089_claude_fresh_screens.json, 2.1.354 with a status line refreshed each second); the snow is drawn
over them here, because the real one ends on 2026-12-30.

The gate cases use the real PaneActivityGate. The board cases use a production-built board, its real HTTP server and the
real listener, on the real clock; only tmux, directorctl and the process table are stood in for. The before-run is
main's code, in a child built from a git archive.
"""

from __future__ import annotations

import io
import json
import logging
import os
import random
import subprocess
import fixture_processes  # SYRD-1252: a child that runs this suite dies with it
import signal
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from tmux_target_fakes import plain_tmux_target

ROOT = Path(__file__).resolve().parents[1]
BEFORE = "b251f388940d508e08eb79fb728994d983b32694"  # main before SYRD-1089
PANE_ENV_PREFIXES = ("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL")
FIXTURE = Path(__file__).resolve().parent / "fixtures/syrd1089_claude_fresh_screens.json"
WORKER = "pgu-app:0.0"
WITHIN_SECONDS = 15.0
CUT = ("narrow_command", "narrow_streaming", "narrow_shell", "narrowest_command", "narrow_ready", "cut_footer")
LATE = ("help_open", "footer_cut_late", "work_late")
CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


SCREENS = json.loads(FIXTURE.read_text())["screens"]


class Pane:
    """A tmux pane showing recorded screens. Each capture is the next frame of what it draws."""

    def __init__(self, started: float, show: str = "snow") -> None:
        self.pid, self.started, self.show = 700, started, show
        self.children: list[tuple[int, int, float]] = []  # pid, session, start
        self.with_starts, self.captures, self.flakes = True, 0, random.Random(1089)

    def frame(self) -> tuple[list[str], int, int]:
        at = self.captures
        name = {"snow": "ready_a", "status_line": ("ready_a", "ready_b")[at % 2], "still": "ready_a", "draft": "ready_a", "resumed": "ready_a",
                "draft_typed_late": "ready_a", "spinner_alone": "turn_spinner", "cut_footer": "ready_a",
                "question": "ready_a", "settles_on_question": "ready_a", "no_composer": "blank",
                "help_open": "ready_a", "footer_cut_late": "ready_a", "work_late": "ready_a"}.get(self.show, self.show)
        rows, (x, y) = list(SCREENS[name]["lines"]), SCREENS[name]["cursor"]
        if self.show == "cut_footer":  # wide enough, but something else filled the line first
            rows = [row.split(" (shift+tab")[0] + " · 12 files changed · es…" if "⏵⏵" in row else row for row in rows]
        if self.show == "help_open":  # `?`: the help stands where the mode line was
            rows = [row if "⏵⏵" not in row else "  ! for bash mode        double tap esc to clear input" for row in rows]
        if self.show == "footer_cut_late" and at >= 2:  # whole at the first look only
            rows = [row.split(" (shift+tab")[0] + " · 12 files changed · es…" if "⏵⏵" in row else row for row in rows]
        if self.show == "work_late" and at >= 2:  # a turn that begins after the first look
            rows = [row + " · esc to interrupt" if "⏵⏵" in row else row for row in rows]
        if self.show == "spinner_alone":  # should the footer ever lose its hint
            rows = [row.replace(" · esc to interrupt", "") for row in rows]
        if self.show == "draft" or (self.show == "draft_typed_late" and at >= 2):
            rows[y], x = "❯ please also look at", 21
        if self.show == "question" or (self.show == "settles_on_question" and at >= 2):
            rows = [f"  drawn {at}", "", " Do you trust the files in this folder?", "", " ❯ 1. Yes, I trust this folder",
                    "   2. No, exit", "", " Enter to confirm · Esc to cancel"] + [""] * 32
            x, y = 1, 4
        if self.show == "resumed":  # what an earlier process's turn left in the transcript
            rows[0], rows[2] = f"  drawn {at}", "✻ Sautéed for 1s · done 5:43 AM · 1 shell still running"
        if self.show in ("turn_spinner", "spinner_alone", "turn_streaming", "shell_running", "no_composer", "draft",
                         "cut_footer", "help_open", "footer_cut_late", "work_late") or self.show.startswith("narrow"):
            rows[0] = f"  drawn {at}"
        if self.show in ("snow", "settles_on_question") and rows[y].startswith("❯"):
            for _ in range(12):  # flakes over the empty cells, the composer's own row included
                row, column = self.flakes.randrange(len(rows)), self.flakes.randrange(6, 74)
                line = rows[row].ljust(76)
                if line[column] == " ":
                    rows[row] = (line[:column] + self.flakes.choice("*.❄") + line[column + 1:]).rstrip()
            rows[3] = rows[3].ljust(58)[:58] + "/snow to turn off"
        return rows, x, y

    def tmux(self, argv, **_kwargs):
        assert plain_tmux_target(argv[argv.index("-t") + 1]) == WORKER, argv
        if argv[1] == "capture-pane":
            rows = self.frame()[0]
            self.captures += 1
            return subprocess.CompletedProcess(argv, 0, "".join(row + "\n" for row in rows), "")
        if "cursor_x" in argv[-1]:
            _rows, x, y = self.frame()
            return subprocess.CompletedProcess(argv, 0, f"{x} {y} 40\n", "")
        return subprocess.CompletedProcess(argv, 0, f"{self.pid}\n" if argv[-1] == "#{pane_pid}" else "0\n", "")

    def table(self):
        rows = [(self.pid, 1, 50, self.pid, self.started)]
        rows += [(pid, self.pid, 5, session, at) for pid, session, at in self.children]
        return rows if self.with_starts else [row[:4] for row in rows]


def gate_on(nl, pane: Pane, store, runtime: str = "claude", **more):
    more.setdefault("sleeper", lambda _seconds: None)
    gate = nl.PaneActivityGate(state_store=store, cursor_position_runner=pane.tmux, capture_pane_runner=pane.tmux,
                               pane_pid_runner=pane.tmux, process_table_reader=pane.table,
                               role_runtimes={"app": runtime}, **more)
    gate.role_targets = {"app": WORKER}
    return gate


def gate_cases(nl) -> dict:
    """The gate's two verdicts on one pane, `ago` seconds after its provider started."""
    seed, hook, stop = "team_launcher.start", "claude.SessionStart", "claude.Stop"
    cases = {
        # What app and ops held on 2026-12-23: the start's own record, and an empty prompt under the snow.
        "snow_after_seed": dict(show="snow", source=seed, ago=30),
        "snow_after_hook": dict(show="snow", source=hook, ago=30),
        "status_line": dict(show="status_line", source=seed, ago=30),
        "snow_on_glm": dict(show="snow", source="claude-glm.SessionStart", ago=30, runtime="claude-glm"),
        # The record is the previous provider's, long ended; this one has begun no turn.
        "snow_after_older_stop": dict(show="snow", source=stop, ago=30, at=-4000),
        "resumed_transcript": dict(show="resumed", source=hook, ago=30),
        "still": dict(show="still", source=seed, ago=30),
        # Still starting, or not a prompt.
        "just_seeded": dict(show="snow", source=seed, ago=4),
        "nothing_drawn": dict(show="no_composer", source=seed, ago=30),
        "question": dict(show="question", source=hook, ago=30),
        "question_opens_while_looking": dict(show="settles_on_question", source=hook, ago=30),
        "draft": dict(show="draft", source=hook, ago=30),
        "draft_typed_while_looking": dict(show="draft_typed_late", source=hook, ago=30),
        # A turn the hooks did not report.
        "spinner_alone": dict(show="spinner_alone", source=hook, ago=30),
        "turn_spinner": dict(show="turn_spinner", source=hook, ago=30),
        "turn_streaming": dict(show="turn_streaming", source=hook, ago=30),
        "shell_running": dict(show="shell_running", source=hook, ago=30),
        # A pane too narrow for the footer's hint, or one whose hint is cut.
        **{name: dict(show=name, source=hook, ago=30) for name in CUT},
        # What the first look saw is not enough: each look asks again (SYRD-1089, Audit's three).
        **{name: dict(show=name, source=hook, ago=30) for name in LATE},
        "tool_called": dict(show="snow", source=hook, ago=30, tool_at=20),
        # Not provably fresh: a turn ran here, or the start time is unknown.
        "after_a_turn": dict(show="snow", source=stop, ago=900, at=300, turn_at=200),
        "cleared_after_a_turn": dict(show="snow", source=hook, ago=900, at=880, turn_at=200),
        "unknown_start": dict(show="snow", source=seed, ago=30, unknown_start=True),
        # Only Claude Code's working signs were measured.
        "codex": dict(show="snow", source=seed, ago=30, runtime="codex"),
        # The turn is over and its command still runs, in a session of its own.
        "command_running": dict(show="still", source=stop, ago=100, at=50, turn_at=20, command_at=60),
    }
    seen = {}
    for name, case in cases.items():
        now = time.time()
        started = now - case["ago"]
        pane = Pane(started, case["show"])
        pane.with_starts = not case.get("unknown_start")
        if "command_at" in case:
            pane.children.append((751, 751, started + case["command_at"]))
        with tempfile.TemporaryDirectory(prefix="syrd1089-gate.") as state_dir:
            store = nl.PaneHookStateStore(Path(state_dir))
            if "turn_at" in case:
                store.write(WORKER, "busy", source="claude.UserPromptSubmit", now=started + case["turn_at"])
            store.write(WORKER, "idle", source=case["source"], now=started + case.get("at", 0.5))
            if "tool_at" in case:
                record = next(Path(state_dir).glob("*.json"))
                record.with_name(record.stem + ".activity.json").write_text(json.dumps(
                    {"at": started + case["tool_at"], "pane_pid": 700, "pane_start_time": 1, "target": WORKER}))
            gate = gate_on(nl, pane, store, case.get("runtime", "claude"))
            verdicts = []
            for ask in (gate.is_busy, gate.pre_send_busy):
                busy = ask(WORKER)
                verdicts.append([busy, gate.last_trace(WORKER).reason])
            seen[name] = verdicts
            if name == "just_seeded":
                seen["just_seeded_wait"] = getattr(gate.last_trace(WORKER), "retry_after", None)
    return seen


def status_of(board_url: str) -> tuple[list[str], dict]:
    """What the real `switchyard status` says of a project whose board is at `board_url`: its lines, and its --json."""
    from scripts import team_launcher

    with tempfile.TemporaryDirectory(prefix="syrd1089-status.") as tmp:
        home = Path(tmp)
        (home / "registry").mkdir()
        (home / "layout.json").write_text('{"Command": "", "SessionRestoreId": 0, "WorkingDirectory": ""}\n')
        config = home / "pgu.json"
        config.write_text(json.dumps({
            "desktop_access": {"mode": "headless"}, "project": "pgu", "project_name": "PGU", "board_url": board_url,
            "layout": str(home / "layout.json"), "repository": str(home / "repo"),
            "roles": [{"role": "app", "slot": 0, "target": WORKER, "tmux_session": "pgu-app", "cli": ["claude"]}]}))
        (home / "registry/pgu.json").write_text(json.dumps(
            {"schema": team_launcher.SWITCHYARD_REGISTRY_SCHEMA, "slug": "pgu", "name": "PGU", "config_path": str(config)}))
        said: list[list[str]] = []
        for as_json in (False, True):
            lines: list[str] = []
            code = team_launcher.switchyard_status_command(
                config_dir=home, registry_dir=home / "registry", json_output=as_json,
                owner_tmux_reader=lambda _config: ({WORKER}, ""), assignments_reader=lambda _config: ({}, ""),
                source_repo=home / "none", switchyard_install_path=home / "none", print_func=lines.append)
            assert code == 0, lines
            said.append(lines)
    return [line for line in said[0] if " for app's pane" in line], json.loads("\n".join(said[1]))


def scenario(root: Path) -> dict:
    for extra in (str(root), str(root / "tests"), str(ROOT / "tests")):
        if extra not in sys.path:
            sys.path.insert(0, extra)
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    import urllib.request

    import ticket_board_write_api_test as fixture
    from assigned_implementation_queue_test import build_board, workflow
    from scripts.session_paths import seed_initial_pane_idle_state
    from scripts.ticket_board import notify_listener as nl
    from temporary_cluster import temporary_cluster

    seen: dict = {"gate": gate_cases(nl)}
    log = io.StringIO()
    handler = logging.StreamHandler(log)
    nl.LOGGER.addHandler(handler)
    nl.LOGGER.setLevel(logging.INFO)
    with temporary_cluster(prefix="s1089", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd1089-state.") as state_dir:
        admin = build_board(fixture, cluster, root, "board")
        app = fixture.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
                                     database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE))
        server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
        fixture.TEST_WRITE_TOKEN = server.write_token
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        app.apply_workflow(workflow(root), expected_revision=0, dry_run=False, caller_role="director")
        store = nl.PaneHookStateStore(Path(state_dir))
        pane = Pane(time.time())
        gate = gate_on(nl, pane, store, sleeper=time.sleep)
        sends: list[tuple[float, str]] = []

        def directorctl(target: str, message: str) -> dict:
            sends.append((time.time(), message))
            store.write(target, "busy", source="claude.UserPromptSubmit")
            return {}

        listener = nl.TicketBoardNotifyListener(
            conninfo=fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener"), project="pgu",
            sender=directorctl, activity_gate=gate.is_working, target_exists=lambda _target: True, poll_seconds=1,
            submission_confirm_seconds=0.4, submission_poll_seconds=0.05)
        listener.delivery_submitter = lambda _target: None

        def get(path: str) -> dict:
            with urllib.request.urlopen(f"{base}{path}") as response:
                return json.loads(response.read())

        def sql(statement: str) -> str:
            return fixture.psql(admin, statement).strip()

        def fresh_start(show: str) -> float:
            pane.started, pane.show = time.time(), show
            seed_initial_pane_idle_state(SimpleNamespace(target=WORKER), pane_state_dir=Path(state_dir),
                                         source="team_launcher.start", now=pane.started)
            return pane.started

        def route(ticket: str) -> None:
            fixture.seed_postgres_ticket(admin, ticket, title="Next", state="analysis", assignee="director",
                                         commit_exempt=True)
            fixture.post_json(base, f"/api/tickets/{ticket}/actions/route", {"state": "in_progress", "assignee": "app"},
                              caller="director")

        def finish(ticket: str) -> None:
            fixture.post_json(base, f"/api/tickets/{ticket}/actions/force_move", {"state": "done", "assignee": "unassigned"},
                              caller="director")

        stop = threading.Event()

        def listen() -> None:
            while not stop.is_set():
                listener.listen_once(max_notifications=listener.delivered_count + 1)

        runner = threading.Thread(target=listen, daemon=True)

        def wait_for(ready, seconds: float) -> bool:
            deadline = time.time() + seconds
            while time.time() < deadline:
                if ready():
                    return True
                time.sleep(0.05)
            return False

        def held_for() -> list[str]:
            return [entry["reason"] for entry in get("/api/diagnostics").get("held_by_pane", [])]

        # 1. A fresh start under the snow, its notice already queued: how long until it is typed.
        route("PGU-901")
        began = fresh_start("snow")
        runner.start()
        seen["starting_held"] = wait_for(lambda: held_for() == ["provider_starting"], 9)
        seen["due_at_age"] = float(sql("SELECT extract(epoch FROM next_attempt_at) FROM ticket_board.ticket_notification_queue "
                                       "WHERE ticket_id = 'PGU-901' AND target_role = 'app';") or 0) - began
        arrived = wait_for(lambda: sends, 45)
        seen["fresh_seconds"] = round(sends[0][0] - began, 1) if arrived else None
        seen["fresh_too_early"] = bool(sends) and sends[0][0] - began < nl.PaneActivityGate.LAUNCHER_SEED_SETTLE_SECONDS
        finish("PGU-901")

        # 2. A question on a fresh pane: held as starting, then for the question; both visible. Answered: delivered.
        sends.clear()
        fresh_start("question")
        route("PGU-902")
        seen["starting_shown"] = wait_for(lambda: held_for() == ["provider_prompt:folder_trust"], 30)
        seen["question_answer"] = get("/api/diagnostics").get("held_by_pane")
        seen["question_ticket"] = get("/api/tickets/PGU-902").get("active_work_delivery")
        seen["question_status"], seen["question_status_json"] = status_of(base)
        seen["question_sends"] = len(sends)
        pane.show = "draft"
        seen["draft_shown"] = wait_for(lambda: held_for() == ["human_composing"], 60)
        seen["draft_sends"] = len(sends)
        seen["traces"] = json.loads(sql("SELECT coalesce(json_agg(busy_reason ORDER BY id), '[]')::text FROM "
                                        "ticket_board.notification_trace WHERE ticket_id = 'PGU-902' AND event = 'gate_defer';"))
        pane.show = "snow"
        seen["released"] = wait_for(lambda: sends, 120)
        seen["quiet_status"], seen["quiet_status_json"] = status_of(base)
        seen["after_delivery"] = [held_for(), (get("/api/tickets/PGU-902").get("active_work_delivery") or {}).get("state")]
        stop.set()
        listener.stop_event.set()
        runner.join(30)
        server.shutdown()
        server.server_close()
    nl.LOGGER.removeHandler(handler)
    seen["log"] = [line for line in log.getvalue().splitlines() if "requeueing" in line]
    return seen


def tree_at(commit: str, into: Path) -> Path:
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", commit], check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(into, filter="data")
    return into


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--scenario":
        print(json.dumps(scenario(Path(sys.argv[2]))))
        return 0

    def child(tree: Path) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith(PANE_ENV_PREFIXES)}
        done = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--scenario", str(tree)], preexec_fn=fixture_processes.child_dies_with_this_process(signal.SIGTERM), cwd=tree, env=env,
                              text=True, capture_output=True)
        assert done.returncode == 0, f"{tree}: {done.stderr[-4000:]}"
        return json.loads(done.stdout.splitlines()[-1])

    now = child(ROOT)
    gate = now["gate"]
    ready, moving = [False, "fresh_pane_ready"], [True, "pane_content_changed"]
    for name in ("snow_after_seed", "snow_after_hook", "status_line", "snow_on_glm", "snow_after_older_stop",
                 "resumed_transcript"):
        check(gate[name] == [ready, ready], f"{name}: an empty prompt under a moving screen is ready: {gate[name]}")
    check(gate["still"] == [ready, ready], f"a still fresh pane is ready too: {gate['still']}")
    check(gate["just_seeded"] == [[True, "provider_starting"]] * 2, f"a CLI just started is not: {gate['just_seeded']}")
    check(gate["just_seeded_wait"] and 0 < gate["just_seeded_wait"] <= 6.5,
          f"and is due when its settling time ends: {gate['just_seeded_wait']}")
    check(gate["nothing_drawn"] == [moving] * 2, f"no prompt drawn yet: {gate['nothing_drawn']}")
    check(gate["question"] == [[True, "provider_prompt:folder_trust"]] * 2, f"a startup question: {gate['question']}")
    check(gate["question_opens_while_looking"] == [[True, "provider_prompt:folder_trust"]] * 2,
          f"a question that opens while the gate looks: {gate['question_opens_while_looking']}")
    check(gate["draft_typed_while_looking"] == [[True, "human_composing"]] * 2,
          f"a draft begun while the gate looks: {gate['draft_typed_while_looking']}")
    check(gate["draft"] == [[True, "human_composing"]] * 2, f"a half-typed draft: {gate['draft']}")
    # SYRD-1183: a turn whose footer says "esc to interrupt" is told by that, before the wait for the screen to move.
    shown = [True, "turn_on_screen"]
    held = {"turn_spinner": [shown] * 2, "turn_streaming": [shown] * 2, "work_late": [moving, shown]}
    for name in ("turn_spinner", "spinner_alone", "turn_streaming", "shell_running", *CUT, *LATE):
        check(gate[name] == held.get(name, [moving] * 2), f"{name}: a turn or command no hook reported still holds: {gate[name]}")
    check(gate["tool_called"] == [moving] * 2, f"a tool ran in this process: {gate['tool_called']}")
    check(gate["cleared_after_a_turn"] == [moving] * 2, f"a turn ran in this process: {gate['cleared_after_a_turn']}")
    check(gate["after_a_turn"][0] == moving, f"a long idle pane keeps the plain comparison: {gate['after_a_turn']}")
    check(gate["unknown_start"] == [moving] * 2, f"no proof of a fresh process: {gate['unknown_start']}")
    check(gate["codex"] == [moving] * 2, f"another runtime: {gate['codex']}")
    check(gate["command_running"][1] == [True, "pane_child_work"], f"real background work: {gate['command_running']}")

    check(now["fresh_seconds"] is not None and now["fresh_seconds"] <= WITHIN_SECONDS and not now["fresh_too_early"],
          f"a fresh start is told within {WITHIN_SECONDS:g} s, after its settling time: {now['fresh_seconds']}")
    check(now["starting_held"] and 9.5 <= now["due_at_age"] <= 11.5,
          f"while it settles its notice is due when that ends, not a backoff later: {now['due_at_age']}")
    check(now["starting_shown"] and now["question_sends"] == 0, f"the question is named, nothing typed: {now['log']}")
    [entry] = now["question_answer"]
    check(entry["role"] == "app" and entry["count"] == 1 and "folder-trust question" in entry["why"]
          and set(entry) == {"role", "count", "oldest_age_seconds", "next_attempt_in_seconds", "reason", "why"},
          f"the board says who waits, and why: {entry}")
    delivery = now["question_ticket"]
    check(delivery["state"] == "pending" and delivery["reason"] == "pane busy"
          and delivery["waiting_because"] == entry["why"], f"so does the ticket: {delivery}")
    [line] = now["question_status"]
    check(line.startswith("switchyard: pgu: 1 notice waits for app's pane, ") and "folder-trust question" in line,
          f"and `switchyard status`: {line}")
    [told] = now["question_status_json"]["waiting_notices"]["pgu"]
    check(told["role"] == "app" and told["why"] == entry["why"], f"and its --json: {told}")
    check(now["quiet_status"] == [] and "waiting_notices" not in now["quiet_status_json"],
          f"neither says anything once it is delivered: {now['quiet_status']}")
    check(now["draft_shown"] and now["draft_sends"] == 0, "a draft typed next is named, and nothing is typed into it")
    check(now["traces"][-2:] == ["provider_prompt:folder_trust", "human_composing"]
          and all(a != b for a, b in zip(now["traces"], now["traces"][1:])),
          f"each new reason is traced once: {now['traces']}")
    check(now["released"] and now["after_delivery"] == [[], "delivered"], f"then delivered: {now['after_delivery']}")
    check(now["log"] and all(line.endswith(")") and "(" in line for line in now["log"])
          and any("(provider_prompt:folder_trust)" in line for line in now["log"])
          and any("(human_composing)" in line for line in now["log"]), f"the log names each reason: {now['log']}")

    with tempfile.TemporaryDirectory(prefix="syrd1089-before.") as scratch:
        before = child(tree_at(BEFORE, Path(scratch)))
    for name in ("snow_after_seed", "snow_after_hook", "status_line", "snow_after_older_stop"):
        check(before["gate"][name][0] == moving, f"before: {name} was taken for work: {before['gate'][name]}")
    check(before["gate"]["turn_streaming"] == [moving] * 2, f"turn_streaming was held as well: {before['gate']['turn_streaming']}")
    for name in ("question", "draft", "command_running", "shell_running", *CUT, "after_a_turn", "codex"):
        check(before["gate"][name] == gate[name], f"{name} is held as before: {before['gate'][name]} / {gate[name]}")
    check(before["fresh_seconds"] is None, f"before: no notice while the snow fell: {before['fresh_seconds']}")
    print(f"fresh start to notice: {now['fresh_seconds']} s; before: none in 45 s of snow")
    print(f"fresh_pane_notice_test: {CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
