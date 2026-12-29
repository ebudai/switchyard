#!/usr/bin/env python3
"""SYRD-1061: agy quota holds and unattended recovery from `agy usage`, not the screen's wording.

No test here calls the real `agy` binary.

Covers every acceptance criterion:
1. Unit tests on recorded `agy_usage.json` and `agy_usage_after_reset.json` fixtures:
   Gemini out until 18:34:27Z, Claude on agy until 27 Dec, disabled bucket ignored,
   missing remaining_fraction means unknown (not zero), failed command, timeout, unreadable JSON.
2. Real listener with a stand-in `agy usage`:
   - quota runs out -> one hold, one Director alert, no reminder or nudge typed while standing;
   - reset passes and quota returns -> hold ends by itself, waiting notice delivered once;
   - reset passes and quota is still 0 -> hold moves to new reset time (no duplicate alert);
   - quota returns early (15-minute recheck) -> hold ends early by itself.
3. Fallback allowance check:
   - fallback on agy whose allowance is out is skipped, and Director's alert gives both reset times;
   - fallback on agy whose allowance has quota is used.
4. Screen backup with `agy usage` failing:
   - all three recorded screens (`app.txt`, `main.txt`, `ops.txt` + `.cursor`) give a hold with
     limit='gemini' and reset 13:34 local; quoted text never raises a hold (SYRD-1026).
5. Quota menu closed with Esc and nothing else typed in all 4 cases:
   open when hold begins, opened during hold, still open after reset, open with no hold recorded
   (in the last two, waiting notice delivered once).
6. Menu that ignores Esc:
   - quota back & nothing running -> 2 Esc tries then 1 restart resuming conversation, notice delivered once;
   - background command running -> no restart until it ends, then 1 restart;
   - first restart refused -> Director notified once, later retry succeeds unattended.
7. Unrecognised menu after quota outage gets no key and is cleared by restart;
   agy menu with no outage gets no key and no restart.
8. Whole outage unattended end-to-end (quota out, menu open, reset, menu closed, notice delivered, work continued).
9. Interrupted role with no notice waiting is told once to continue when hold ends.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()
os.environ.pop("TICKET_BOARD_PROJECT", None)

import provider_quota_hold_test as rigs  # noqa: E402
import ticket_board_write_api_test as fixture  # noqa: E402
from assigned_implementation_queue_test import build_board, workflow  # noqa: E402
from scripts.ticket_board import (  # noqa: E402
    agy_menu_recovery,
    agy_usage,
    notify_listener as nl,
    provider_prompt,
    provider_quota,
    quota_hold,
)
from temporary_cluster import temporary_cluster  # noqa: E402
from tmux_target_fakes import plain_tmux_target  # noqa: E402
import fixture_processes  # noqa: E402

FIXTURES = ROOT / "tests/fixtures/syrd1061_agy_quota"
HOOK = ROOT / "scripts/ticket-board-pane-idle-hook"
RULE = "─" * 106
GEMINI_FOOTER = "? for shortcuts                                                                auto · Gemini Neon · medium"
CLAUDE_FOOTER = "? for shortcuts                                                             auto · Claude Opus 5.5 · high"
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def load_fixture_screen(name: str) -> tuple[list[str], int]:
    lines = (FIXTURES / f"{name}.txt").read_text(encoding="utf-8").splitlines()
    cur_text = (FIXTURES / f"{name}.cursor").read_text(encoding="utf-8").strip()
    cy = int(cur_text.split()[0].split("=")[1].split(",")[1])
    return lines, cy


def idle_screen(footer: str = GEMINI_FOOTER) -> tuple[list[str], int]:
    lines = ["  Previous response.", "", RULE, ">", RULE, footer]
    return lines, 3


def unrecognised_menu_screen(footer: str = GEMINI_FOOTER) -> tuple[list[str], int]:
    lines = [
        "  Previous response.",
        "",
        RULE,
        ">",
        RULE,
        "Select an option",
        "",
        "> Option alpha",
        "  Option beta",
        "",
        "Keyboard: ↑/↓ Navigate  enter Select  esc Close",
        "",
        footer,
    ]
    return lines, len(lines) - 1


def usage_json(*, gemini_frac: float | None, gemini_reset: str, claude_frac: float | None, claude_reset: str) -> str:
    g_bucket: dict = {"id": "gemini-5h", "window": "5h", "reset_time": gemini_reset}
    if gemini_frac is not None:
        g_bucket["remaining_fraction"] = gemini_frac
    c_bucket: dict = {"id": "3p-weekly", "window": "weekly", "reset_time": claude_reset}
    if claude_frac is not None:
        c_bucket["remaining_fraction"] = claude_frac
    return json.dumps({
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.75, "reset_time": "2026-12-29T13:12:27Z"},
                            g_bucket,
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            c_bucket,
                            {"id": "3p-5h", "window": "5h", "disabled": True, "remaining_fraction": 1},
                        ],
                    },
                ],
            },
        },
    })


def run_unit_checks() -> None:
    t0 = datetime(2026, 12, 22, 12, 39, tzinfo=ZoneInfo("America/New_York")).timestamp()

    # 1. Recorded agy_usage.json during outage.
    r_out = agy_usage.parse_usage_json((FIXTURES / "agy_usage.json").read_text(encoding="utf-8"), read_at=t0)
    check(r_out is not None and r_out.ok, "recorded agy_usage.json parses cleanly")
    gem = r_out.allowance("gemini")
    cla = r_out.allowance("claude")
    check(gem is not None and gem.out is True and provider_quota.iso(gem.reset_at) == "2026-12-22T18:34:27+00:00",
          f"Gemini out until 18:34:27Z: {gem}")
    check(cla is not None and cla.out is True and provider_quota.iso(cla.reset_at) == "2026-12-27T04:50:09+00:00",
          f"Claude on agy out until 27 Dec (disabled 3p-5h ignored): {cla}")

    # 2. Recorded agy_usage_after_reset.json.
    r_after = agy_usage.parse_usage_json((FIXTURES / "agy_usage_after_reset.json").read_text(encoding="utf-8"), read_at=t0 + 3600)
    check(r_after is not None and r_after.allowance("gemini").out is False, "Gemini available after reset")
    check(r_after.allowance("claude").out is True, "Claude still out after Gemini reset")

    # 3. Latest reset_time among multiple exhausted buckets.
    multi = json.dumps({
        "status": "SUCCESS",
        "command": {"name": "usage", "data": {"groups": [{"name": "Gemini Models", "buckets": [
            {"id": "gemini-5h", "remaining_fraction": 0, "reset_time": "2026-12-22T18:34:27Z"},
            {"id": "gemini-weekly", "remaining_fraction": 0, "reset_time": "2026-12-29T13:12:27Z"},
        ]}]}},
    })
    r_multi = agy_usage.parse_usage_json(multi, read_at=t0)
    check(r_multi is not None and provider_quota.iso(r_multi.allowance("gemini").reset_at) == "2026-12-29T13:12:27+00:00",
          "latest reset_time wins across exhausted buckets")

    # 4. Missing remaining_fraction means unknown (None), NOT zero!
    missing_raw = usage_json(gemini_frac=None, gemini_reset="2026-12-22T18:34:27Z", claude_frac=1.0, claude_reset="2026-12-27T04:50:09Z")
    r_miss = agy_usage.parse_usage_json(missing_raw, read_at=t0)
    check(r_miss is not None and r_miss.allowance("gemini").out is None,
          f"missing remaining_fraction means unknown (None), not zero: {r_miss}")
    check(r_miss.allowance("claude").out is False, "claude still known available")

    # 5. Unreadable / non-SUCCESS JSON.
    check(agy_usage.parse_usage_json("not json at all", read_at=t0) is None, "unreadable JSON returns None")
    check(agy_usage.parse_usage_json('{"status":"ERROR"}', read_at=t0) is None, "non-SUCCESS status returns None")

    # 6. Non-blocking tracker handles failed command & unreadable output without blocking.
    class FakeProc:
        def __init__(self, rc: int | None, out: str = "", err: str = ""):
            self.rc = rc
            self.out = out
            self.err = err
            self.killed = False
            self.pid = -1

        def poll(self):
            return self.rc

        def kill(self):
            self.killed = True
            self.rc = -9

        def wait(self, timeout=None):
            return self.rc

    class DummyObj:
        pass

    gate_f, listener_f = DummyObj(), DummyObj()
    tracker = agy_usage.AgyUsageTracker()

    def spawn_fail(cmd, *, stdout, stderr, **_kw):
        stderr.write("agy failed\n")
        return FakeProc(1)

    listener_f.agy_usage_spawn = spawn_fail
    check(tracker.trigger(listener_f, gate_f, 100.0) is None and tracker.last_failed_at == 100.0,
          "failed command records failure without blocking")

    tracker2 = agy_usage.AgyUsageTracker()

    def spawn_bad_json(cmd, *, stdout, stderr, **_kw):
        stdout.write("{broken")
        return FakeProc(0)

    listener_f.agy_usage_spawn = spawn_bad_json
    check(tracker2.trigger(listener_f, gate_f, 200.0) is None and tracker2.last_failed_at == 200.0,
          "unreadable output records failure without blocking")

    # 6b. Hung `agy usage` child is killed after timeout (kills never-timeout mutant).
    tracker_hung = agy_usage.AgyUsageTracker()
    hung_proc = FakeProc(None)  # poll() stays None forever until killed

    def spawn_hung(cmd, *, stdout, stderr, **_kw):
        return hung_proc

    listener_f.agy_usage_spawn = spawn_hung
    check(tracker_hung.trigger(listener_f, gate_f, 1000.0) is None and tracker_hung.in_flight(),
          "hung agy usage stays in_flight before timeout")
    check(tracker_hung.reap(1000.0 + agy_usage.DEFAULT_TIMEOUT_SECONDS + 1.0) is None
          and not tracker_hung.in_flight() and hung_proc.killed
          and tracker_hung.last_error == "agy usage timed out",
          f"hung agy usage killed after timeout: killed={hung_proc.killed}, err={tracker_hung.last_error}")

    # 6c. Default retry delays are 5, 15, 30, 60 minutes without test override.
    check(agy_menu_recovery.retry_delays(DummyObj(), environ={}) == (300.0, 900.0, 1800.0, 3600.0),
          "default retry delays are 5, 15, 30, 60 minutes")

    # 7. Screen backup unit checks on all 3 recorded screens + arbitrary plan name + date reset + SYRD-1026 quote.
    for name in ("app", "main", "ops"):
        lines, cy = load_fixture_screen(name)
        got = provider_quota.agy_quota(lines, cy, observed=t0, zone="America/New_York")
        check(got is not None and got["kind"] == "quota" and got["limit"] == "gemini",
              f"recorded {name}.txt yields gemini quota hold: {got}")
        local_dt = datetime.fromtimestamp(got["reset_at"], ZoneInfo("America/New_York"))
        check((local_dt.hour, local_dt.minute) == (13, 34), f"recorded {name}.txt reset is 13:34 local: {local_dt}")

    pro_lines = [
        "⚠ You've reached your Google AI Pro quota limit. Resets Dec 27, 4:50 AM.",
        "Error ID: err-pro",
        RULE,
        ">",
        RULE,
        GEMINI_FOOTER,
    ]
    got_pro = provider_quota.agy_quota(pro_lines, 3, observed=t0, zone="America/New_York")
    check(got_pro is not None and got_pro["reset_at"] is not None, f"other plan name + date reset parsed: {got_pro}")
    pro_dt = datetime.fromtimestamp(got_pro["reset_at"], ZoneInfo("America/New_York"))
    check((pro_dt.month, pro_dt.day, pro_dt.hour, pro_dt.minute) == (12, 27, 4, 50), f"date reset exact: {pro_dt}")

    # SYRD-1026: indented quote of new wording must never trigger a hold.
    quoted = [
        "  Here is what the error looked like:",
        "",
        "    ⚠ You've reached your Google AI Ultra quota limit. Resets 1:34 PM.",
        RULE,
        ">",
        RULE,
        GEMINI_FOOTER,
    ]
    check(provider_quota.agy_quota(quoted, 4, observed=t0, zone="America/New_York") is None,
          "quoted new agy quota sentence never raises a hold")

    # Menu detection: requires both title and 'esc Close' footer.
    app_lines, _ = load_fixture_screen("app")
    pr_app = provider_prompt.open_prompt(app_lines)
    check(pr_app is not None and pr_app.kind == "agy_quota_limit", f"app.txt menu recognised as agy_quota_limit: {pr_app}")
    no_esc_footer = [line.replace("esc Close", "enter Confirm") for line in app_lines]
    pr_no_esc = provider_prompt.open_prompt(no_esc_footer)
    check(pr_no_esc is not None and pr_no_esc.kind == "menu",
          f"without 'esc Close' footer, menu is NOT agy_quota_limit (never gets Esc): {pr_no_esc}")


def run_listener_scenarios() -> None:
    os.environ[quota_hold.GRACE_ENV] = "0.0"
    os.environ[quota_hold.RECHECK_ENV] = "120.0"
    os.environ[agy_usage.FRESH_ENV] = "300.0"
    os.environ[agy_usage.RECHECK_ENV] = "900.0"
    os.environ[agy_usage.FAILURE_BACKOFF_ENV] = "1.0"

    with temporary_cluster(prefix="syrd1061-", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd1061.") as tmp:
        admin = build_board(fixture, cluster, ROOT, "board")
        service_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
        listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets",
            project="pgu", ticket_prefix="PGU", database_url=service_url,
        )
        server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
        fixture.TEST_WRITE_TOKEN = server.write_token
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        providers: dict[str, rigs.Provider] = {}
        try:
            def sql(statement: str) -> str:
                return fixture.psql(admin, statement).strip()

            def act(ticket: str, op: str, who: str, **body):
                return fixture.post_json(base, f"/api/tickets/{ticket}/actions/{op}", body, caller=who)

            def holds_api() -> dict:
                with urllib.request.urlopen(base + "/api/provider-holds", timeout=10) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            doc = workflow(ROOT)
            for r in doc["roles"]:
                if r["name"] in ("main", "app", "ops"):
                    r["runtime"] = "agy"
                    r["ephemeral"] = True
                    r["fallbacks"] = [{"runtime": "agy", "model": "claude-opus-5-5-high"}]
            app.apply_workflow(doc, expected_revision=0, dry_run=False, caller_role="director")

            state_dir = Path(tmp) / "state"
            sess_dir = Path(tmp) / "sessions"
            store = nl.PaneHookStateStore(state_dir)
            roles = ("director", "main", "app", "ops")
            targets = {r: f"pgu-{r}:0.0" for r in roles}
            runtimes = {"director": "claude", "main": "agy", "app": "agy", "ops": "agy"}
            for role in roles:
                p = rigs.Provider(Path(tmp))
                providers[role] = p
                sql(f"SELECT ticket_board.register_role_runtime('{role}', '{runtimes[role]}', '{targets[role]}', "
                    f"'/tmp', '/tmp', {p.pid}, {p.ticks}, {os.getuid()}, 0);")
                if role == "director":
                    store.write(targets[role], "idle", source="claude.Stop", now=time.time() - 600)

            def run_hook(role: str, state: str, source: str, stdin_obj: dict | None = None) -> None:
                providers[role].run(
                    [sys.executable, str(HOOK), state, "--source", source,
                     "--state-dir", str(state_dir), "--session-dir", str(sess_dir)],
                    stdin=json.dumps(stdin_obj or {"session_id": f"{role}-sess-1"}),
                    env={"TICKET_BOARD_PANE_TARGET": targets[role], "PATH": os.environ.get("PATH", "")},
                )

            for role in ("main", "app", "ops"):
                run_hook(role, "idle", "gemini.SessionStart", {"session_id": f"{role}-sess-1"})

            director_screen = (["", RULE, "❯\xa0", RULE, "  ? for shortcuts"], 2)
            screens: dict[str, tuple[list[str], int]] = {
                targets["director"]: director_screen,
                targets["main"]: idle_screen(),
                targets["app"]: idle_screen(),
                targets["ops"]: idle_screen(),
            }
            keys_sent: list[tuple[str, str]] = []
            esc_ignores: set[str] = set()
            bg_children: dict[str, list[object]] = {}
            fake_now = [time.time()]

            def tmux(argv, **_kwargs):
                argv = [str(part) for part in argv]
                target = plain_tmux_target(argv[argv.index("-t") + 1]) if "-t" in argv else ""
                if argv[:2] == ["tmux", "send-keys"]:
                    key = argv[-1]
                    role = next(r for r, t in targets.items() if t == target)
                    keys_sent.append((role, key))
                    if key == "Escape" and role not in esc_ignores:
                        screens[target] = idle_screen()
                    return subprocess.CompletedProcess(argv, 0, "", "")
                rows, cy = screens[target]
                if argv[:2] == ["tmux", "capture-pane"]:
                    return subprocess.CompletedProcess(argv, 0, "\n".join(rows) + "\n", "")
                if argv[:2] == ["tmux", "display-message"]:
                    if "cursor_x" in argv[-1]:
                        return subprocess.CompletedProcess(argv, 0, f"2 {cy} {len(rows)}\n", "")
                    if argv[-1] == "#{pane_pid}":
                        role = next(r for r, t in targets.items() if t == target)
                        return subprocess.CompletedProcess(argv, 0, f"{providers[role].pid}\n", "")
                    return subprocess.CompletedProcess(argv, 0, "0\n", "")
                raise AssertionError(f"unexpected tmux call {argv}")

            def proc_table():
                rows = []
                for r, extra in bg_children.items():
                    if extra:
                        rows.append((providers[r].pid, 1, 10, providers[r].pid, float(providers[r].ticks)))
                        for idx, _cmd in enumerate(extra, 1):
                            child_pid = 900000 + idx
                            rows.append((child_pid, providers[r].pid, 10, child_pid, float(providers[r].ticks + idx)))
                return rows

            gate = nl.PaneActivityGate(
                state_store=store, client_activity_runner=tmux, cursor_position_runner=tmux,
                capture_pane_runner=tmux, pane_pid_runner=tmux, process_table_reader=proc_table,
                sleeper=lambda _s: None, director_startup_hold_seconds=0, role_runtimes=runtimes,
            )
            gate.key_runner = tmux
            gate.wall_clock = lambda: fake_now[0]
            gate.agy_menu_retry_delays = (5.0, 15.0, 30.0, 60.0)

            usage_mode: list[object] = [None]  # None -> ok default, callable or str or Exception
            fallback_switches: list[dict] = []
            menu_restarts: list[str] = []
            restart_behavior: list[object] = [None]

            def agy_reader():
                val = usage_mode[0]
                if isinstance(val, Exception):
                    raise val
                if callable(val):
                    return val()
                return val

            gate.agy_usage_reader = agy_reader

            def menu_restarter(role: str) -> dict:
                menu_restarts.append(role)
                beh = restart_behavior[0]
                if callable(beh):
                    return beh(role)
                screens[targets[role]] = idle_screen()
                return {"status": "restarted", "role": role, "resumed_conversation": f"{role}-sess-1"}

            gate.agy_menu_restarter = menu_restarter
            sends: list[tuple[str, str]] = []

            def sender(target: str, message: str) -> dict:
                role = next(r for r, t in targets.items() if t == target)
                sends.append((role, message))
                if role == "director":
                    store.write(target, "busy", source="claude.UserPromptSubmit")
                    store.write(target, "idle", source="claude.Stop")
                else:
                    run_hook(role, "busy", "gemini.PreInvocation")
                    run_hook(role, "idle", "gemini.PostInvocation")
                return {}

            nl.TicketBoardNotifyListener._wait_for_notification = lambda _self, _conn: False

            def one_pass(*, enable_fallback_switcher: bool = True) -> None:
                listener = nl.TicketBoardNotifyListener(
                    conninfo=listener_url, project="pgu", sender=sender, activity_gate=gate.is_working,
                    target_exists=lambda _t: True, poll_seconds=0, submission_confirm_seconds=0.2,
                    submission_poll_seconds=0.05,
                )
                listener.delivery_submitter = lambda _t: None
                listener.unresolved_turn_grace_seconds = 0
                if enable_fallback_switcher:
                    def fb_switch(meta: dict) -> dict:
                        fallback_switches.append(meta)
                        return {"status": "switched"}
                    listener.fallback_switcher = fb_switch
                listener.listen_once(max_notifications=50)

            # Start with quota available and route PGU-1 -> app, PGU-2 -> ops.
            t_base = fake_now[0]
            usage_mode[0] = usage_json(
                gemini_frac=0.9, gemini_reset=provider_quota.iso(t_base + 1800),
                claude_frac=0.0, claude_reset="2026-12-27T04:50:09Z",
            )
            for tid, role in (("PGU-1", "app"), ("PGU-2", "ops")):
                fixture.seed_postgres_ticket(admin, tid, title=tid, state="analysis", assignee="director", commit_exempt=True)
                act(tid, "route", "director", state="in_progress", assignee=role)
            one_pass()
            one_pass()
            mark = len(sends)

            # === Scenario 1: Unattended outage: quota out (both Gemini & Claude fallback), menu open, no reminders, reset -> Esc -> delivered, ops continued ===
            reset_1 = fake_now[0] + 60.0
            usage_mode[0] = usage_json(
                gemini_frac=0.0, gemini_reset=provider_quota.iso(reset_1),
                claude_frac=0.0, claude_reset="2026-12-27T04:50:09Z",
            )
            # app hits quota error with menu open; ops was interrupted with no waiting notice.
            run_hook("app", "busy", "gemini.PreInvocation")
            screens[targets["app"]] = load_fixture_screen("app")
            run_hook("app", "idle", "gemini.Stop", {"fullyIdle": True})
            run_hook("ops", "busy", "gemini.PreInvocation")
            run_hook("ops", "idle", "gemini.Stop", {"fullyIdle": True})
            # Queue a waiting notice for app (a comment on PGU-1).
            act("PGU-1", "add_comment", "director", text="please check this when quota returns")
            keys_mark = len(keys_sent)
            one_pass()
            one_pass()

            # Check: hold began for app/ops/main, 1 Director alert giving BOTH reset times, fallback skipped!
            cur_holds = {h["role"]: h for h in holds_api()["holds"] if h["state"] == "held"}
            check("app" in cur_holds and cur_holds["app"]["source"] == "agy.usage" and cur_holds["app"]["limit"] == "gemini",
                  f"app held via agy.usage: {cur_holds}")
            check(len(fallback_switches) == 0, f"Claude fallback with 0 quota was skipped: {fallback_switches}")
            dir_alerts = [m for r, m in sends[mark:] if r == "director"]
            check(len(dir_alerts) == 1 and "fallback claude on agy also out" in dir_alerts[0] and "2026-12-27 04:50 UTC" in dir_alerts[0],
                  f"Director got 1 alert with both reset times: {dir_alerts}")
            # Check: menu open when hold began was closed with Esc and nothing else!
            app_keys = [k for r, k in keys_sent[keys_mark:] if r == "app"]
            check(app_keys == ["Escape"], f"open menu closed with Escape only: {app_keys}")
            # Check: NO reminder, nudge, or waiting notice typed to app or ops while held!
            app_ops_sends = [(r, m) for r, m in sends[mark:] if r in ("app", "ops")]
            check(not app_ops_sends, f"no reminder/nudge/notice typed while held: {app_ops_sends}")

            # Menu re-opens DURING the hold (e.g. background task finished) -> closed with Esc!
            screens[targets["app"]] = load_fixture_screen("app")
            keys_mark2 = len(keys_sent)
            one_pass()
            check([k for r, k in keys_sent[keys_mark2:] if r == "app"] == ["Escape"],
                  "menu opened during hold closed with Escape only")

            # Reset passes, but first reading at reset STILL shows 0 with a later reset -> hold extended, no duplicate alert!
            fake_now[0] = reset_1 + 5.0
            reset_2 = fake_now[0] + 120.0
            usage_mode[0] = usage_json(
                gemini_frac=0.0, gemini_reset=provider_quota.iso(reset_2),
                claude_frac=0.0, claude_reset="2026-12-27T04:50:09Z",
            )
            one_pass()
            one_pass()
            app_ext = [h for h in holds_api()["holds"] if h["role"] == "app" and h["state"] == "held"]
            check(len(app_ext) == 1, f"still-0 at reset extends hold: {app_ext}")
            check(len([m for r, m in sends[mark:] if r == "director"]) == 1,
                  "extending hold at reset emits NO duplicate Director alert")

            # Menu still open after reset -> Esc closes it, hold ends, waiting notice delivered once to app,
            # AND ops (interrupted with NO waiting notice) gets ONE continuation message!
            screens[targets["app"]] = load_fixture_screen("app")
            fake_now[0] = reset_2 + 5.0
            usage_mode[0] = usage_json(
                gemini_frac=1.0, gemini_reset=provider_quota.iso(reset_2 + 18000),
                claude_frac=0.0, claude_reset="2026-12-27T04:50:09Z",
            )
            keys_mark3 = len(keys_sent)
            sends_before_end = len(sends)
            one_pass()
            one_pass()
            check([k for r, k in keys_sent[keys_mark3:] if r == "app"] == ["Escape"],
                  "menu still open after reset closed with Escape only")
            ended_holds = {h["role"]: h for h in holds_api()["holds"] if h["state"] == "ended" and h["end_reason"] == "agy_usage_recovered"}
            check("app" in ended_holds and "ops" in ended_holds, f"holds ended automatically: {ended_holds}")
            app_delivered = [m for r, m in sends[sends_before_end:] if r == "app"]
            ops_delivered = [m for r, m in sends[sends_before_end:] if r == "ops"]
            app_updates = [m for m in app_delivered if "new comment" in m]
            ops_continues = [m for m in ops_delivered if "quota is back" in m]
            check(len(app_updates) == 1, f"waiting notice delivered once to app: {app_delivered}")
            check(len(ops_continues) == 1, f"interrupted ops with no waiting notice told once to continue: {ops_delivered}")

            # === Scenario 2: Early quota return (15-minute recheck while hold stands) ===
            fake_now[0] += 10.0
            reset_far = fake_now[0] + 7200.0
            usage_mode[0] = usage_json(
                gemini_frac=0.0, gemini_reset=provider_quota.iso(reset_far),
                claude_frac=0.0, claude_reset="2026-12-27T04:50:09Z",
            )
            # Trigger reading via warning on app screen.
            run_hook("app", "busy", "gemini.PreInvocation")
            screens[targets["app"]] = load_fixture_screen("main")
            run_hook("app", "idle", "gemini.Stop", {"fullyIdle": True})
            one_pass()
            check(any(h["role"] == "app" and h["state"] == "held" for h in holds_api()["holds"]), "hold began for early-return test")
            # Advance 16 minutes (past 15-min recheck, well before 2-hour reset), quota returns early!
            screens[targets["app"]] = idle_screen()
            fake_now[0] += 960.0
            usage_mode[0] = usage_json(
                gemini_frac=0.8, gemini_reset=provider_quota.iso(reset_far),
                claude_frac=0.0, claude_reset="2026-12-27T04:50:09Z",
            )
            one_pass()
            check(not any(h["role"] == "app" and h["state"] == "held" for h in holds_api()["holds"]),
                  "early quota return (15m recheck) ended hold before reset time")

            # === Scenario 3: Fallback WITH quota IS used ===
            fallback_switches.clear()
            fake_now[0] += 60.0
            usage_mode[0] = usage_json(
                gemini_frac=0.0, gemini_reset=provider_quota.iso(fake_now[0] + 3600),
                claude_frac=0.9, claude_reset="2026-12-27T04:50:09Z",
            )
            run_hook("app", "busy", "gemini.PreInvocation")
            screens[targets["app"]] = load_fixture_screen("main")
            run_hook("app", "idle", "gemini.Stop", {"fullyIdle": True})
            one_pass()
            one_pass()
            check(any(sw["role"] == "app" and sw["fallback_model"] == "claude-opus-5-5-high" for sw in fallback_switches),
                  f"usable Claude fallback on agy IS switched to: {fallback_switches}")
            # Restore quota and clear holds for next scenarios.
            fake_now[0] += 960.0
            usage_mode[0] = usage_json(
                gemini_frac=1.0, gemini_reset=provider_quota.iso(fake_now[0] + 18000),
                claude_frac=1.0, claude_reset="2026-12-27T04:50:09Z",
            )
            screens[targets["app"]] = idle_screen()
            one_pass()
            sql("UPDATE ticket_board.role_provider_fallbacks SET ended_at = clock_timestamp() WHERE ended_at IS NULL;")

            # === Scenario 4: Menu open with NO hold recorded -> Esc closes it, waiting notice delivered once ===
            screens[targets["app"]] = load_fixture_screen("app")
            act("PGU-1", "add_comment", "director", text="no-hold menu test")
            keys_mark4 = len(keys_sent)
            sends_mark4 = len(sends)
            one_pass()
            one_pass()
            check([k for r, k in keys_sent[keys_mark4:] if r == "app"] == ["Escape"],
                  "menu open with no hold closed with Escape only")
            check(len([m for r, m in sends[sends_mark4:] if r == "app" and "new comment" in m]) == 1,
                  "waiting notice delivered once after closing menu with no hold")

            # === Scenario 5: Menu ignores Esc -> background work defers restart -> first restart refused -> retry succeeds ===
            esc_ignores.add("app")
            menu_restarts.clear()
            screens[targets["app"]] = load_fixture_screen("app")
            act("PGU-1", "add_comment", "director", text="esc-ignored recovery test")
            # Put a background command running under app's pane -> must NOT restart!
            bg_children["app"] = ["sleep 999"]
            keys_mark5 = len(keys_sent)
            one_pass()
            check([k for r, k in keys_sent[keys_mark5:] if r == "app"] == ["Escape", "Escape"],
                  "tried Escape twice before considering restart")
            check(len(menu_restarts) == 0, "no restart while background command is running")

            # Background command ends; first restart is refused -> Director notified once; retry after delay succeeds!
            bg_children["app"] = []
            attempts_seen = [0]

            def refuse_then_succeed(role: str) -> dict:
                attempts_seen[0] += 1
                if attempts_seen[0] == 1:
                    return {"status": "refused", "role": role, "detail": "transient lock"}
                screens[targets[role]] = idle_screen()
                return {"status": "restarted", "role": role, "resumed_conversation": f"{role}-sess-1"}

            restart_behavior[0] = refuse_then_succeed
            dir_before_rec = len([m for r, m in sends if r == "director" and "restarting app with its conversation resumed" in m])
            one_pass()
            one_pass()
            check(len(menu_restarts) == 1, f"first restart attempted once bg ended: {menu_restarts}")
            dir_after_rec1 = len([m for r, m in sends if r == "director" and "restarting app with its conversation resumed" in m])
            check(dir_after_rec1 == dir_before_rec + 1, "Director told once for information")
            # Advance past first retry delay (5s in test config) -> retries whole sequence and succeeds!
            fake_now[0] += 10.0
            sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() WHERE dead_lettered_at IS NULL;")
            sends_before_retry = len(sends)
            one_pass()
            one_pass()
            check(len(menu_restarts) == 2, f"second restart attempted after backoff and succeeded: {menu_restarts}")
            dir_after_rec2 = len([m for r, m in sends if r == "director" and "restarting app with its conversation resumed" in m])
            check(dir_after_rec2 == dir_after_rec1, "Director NOT spammed on retry")
            check(any("new comment" in m for r, m in sends[sends_before_retry:] if r == "app"),
                  "waiting notice delivered once after restart cleared menu")
            esc_ignores.discard("app")
            restart_behavior[0] = None

            # === Scenario 6: Unrecognised menu after outage (no key, cleared by restart) vs no outage (no key, no restart) ===
            menu_restarts.clear()
            # First, clear outage memory for main (no recent outage) and show unrecognised menu -> NO key, NO restart!
            agy_menu_recovery.state_for(gate).last_outage_at.pop("main", None)
            screens[targets["main"]] = unrecognised_menu_screen()
            keys_mark6 = len(keys_sent)
            one_pass()
            check(not [k for r, k in keys_sent[keys_mark6:] if r == "main"],
                  "unrecognised menu with no outage gets no key")
            check("main" not in menu_restarts, "unrecognised menu with no outage gets no restart")

            # Now record a recent outage for main and run pass -> STILL no key, but cleared by restart!
            agy_menu_recovery.note_outage(gate, "main", fake_now[0] - 30.0)
            keys_mark7 = len(keys_sent)
            one_pass()
            check(not [k for r, k in keys_sent[keys_mark7:] if r == "main"],
                  "unrecognised menu after quota outage gets no key")
            check("main" in menu_restarts, "unrecognised menu after quota outage IS cleared by restart")
            screens[targets["main"]] = idle_screen()

            # === Scenario 7: Stale 'available' reading left in place + `agy usage` failing -> screen backup STILL holds ===
            sql("DELETE FROM ticket_board.provider_quota_holds;")
            # Leave a 1-hour-old "available" reading in place (do NOT clear tracker.reading!).
            tracker_7 = agy_usage.tracker_for(gate)
            stale_ok = agy_usage.parse_usage_json(
                usage_json(
                    gemini_frac=1.0, gemini_reset=provider_quota.iso(fake_now[0] + 18000),
                    claude_frac=1.0, claude_reset="2026-12-27T04:50:09Z",
                ),
                read_at=fake_now[0] - 3600.0,
            )
            tracker_7.reading = stale_ok
            tracker_7.last_failed_at = None
            tracker_7.warning_seen_at.clear()
            tracker_7.probed_warning_key.clear()
            usage_mode[0] = RuntimeError("agy usage unavailable")
            os.environ["TZ"] = "America/New_York"
            for role, fx_name in (("app", "app"), ("main", "main"), ("ops", "ops")):
                run_hook(role, "busy", "gemini.PreInvocation")
                screens[targets[role]] = load_fixture_screen(fx_name)
                run_hook(role, "idle", "gemini.Stop", {"fullyIdle": True})
            one_pass(enable_fallback_switcher=False)
            backup_holds = {h["role"]: h for h in holds_api()["holds"] if h["state"] == "held"}
            for role in ("app", "main", "ops"):
                check(role in backup_holds and backup_holds[role]["source"] == "agy.screen"
                      and backup_holds[role]["limit"] == "gemini" and backup_holds[role]["reset_at"] is not None,
                      f"screen backup held {role} despite stale 'available' reading when agy usage failed: {backup_holds.get(role)}")

            # === Scenario 8 (Audit #2, #3, #4, #5, #6 & mutants): async spawn, no probe spam, no typing into open menu, dead-pane retry, director guard, SYRD-1038 auto-off ===
            sql("DELETE FROM ticket_board.provider_quota_holds;")
            screens[targets["app"]] = idle_screen()
            screens[targets["main"]] = idle_screen()
            screens[targets["ops"]] = idle_screen()
            # 8a. Async real child via `agy_usage_spawn` (0.3s child) with 100s-old "available" reading ->
            # first quota error stops typing immediately (requeues agy_usage_check_pending), 0 notices/reminders typed!
            gate.agy_usage_reader = None
            async_calls = [0]
            async_payload = [usage_json(
                gemini_frac=0.0, gemini_reset=provider_quota.iso(fake_now[0] + 3600),
                claude_frac=0.0, claude_reset="2026-12-27T04:50:09Z",
            )]

            def async_spawn(_cmd, *, stdout, stderr, **_kw):
                async_calls[0] += 1
                code = f"import time, sys; time.sleep(0.3); sys.stdout.write({async_payload[0]!r})"
                return subprocess.Popen([sys.executable, "-c", code], stdout=stdout, stderr=stderr, text=True, start_new_session=True)

            gate.agy_usage_spawn = async_spawn
            tracker_8 = agy_usage.tracker_for(gate)
            tracker_8.reading = agy_usage.parse_usage_json(
                usage_json(gemini_frac=1.0, gemini_reset=provider_quota.iso(fake_now[0] + 18000),
                           claude_frac=1.0, claude_reset="2026-12-27T04:50:09Z"),
                read_at=fake_now[0] - 100.0,
            )
            tracker_8.last_failed_at = None
            tracker_8.warning_seen_at.clear()
            tracker_8.probed_warning_key.clear()
            run_hook("app", "busy", "gemini.PreInvocation")
            screens[targets["app"]] = load_fixture_screen("main")
            run_hook("app", "idle", "gemini.Stop", {"fullyIdle": True})
            act("PGU-1", "add_comment", "director", text="must not type while async probe runs")
            sends_mark8 = len(sends)
            one_pass(enable_fallback_switcher=False)
            check(not [m for r, m in sends[sends_mark8:] if r == "app"],
                  f"async probe in flight stops typing immediately (0 notices/reminders): {sends[sends_mark8:]}")
            time.sleep(0.5)
            fake_now[0] += 5.0
            one_pass(enable_fallback_switcher=False)
            check(any(h["role"] == "app" and h["state"] == "held" and h["source"] == "agy.usage" for h in holds_api()["holds"]),
                  "hold recorded cleanly once async child finished")
            # 8b (Audit #3): 10 more 5-second passes with error still on screen -> NO extra `agy usage` calls, history stays 1!
            calls_after_hold = async_calls[0]
            for _ in range(10):
                fake_now[0] += 5.0
                one_pass(enable_fallback_switcher=False)
            check(async_calls[0] == calls_after_hold,
                  f"no repeated agy usage calls on every 5s pass while error stays on screen: before={calls_after_hold}, after={async_calls[0]}")
            hist_len = int(sql("SELECT jsonb_array_length(history) FROM ticket_board.provider_quota_holds WHERE role = 'app' AND state = 'held' LIMIT 1;"))
            check(hist_len == 1, f"hold history does not grow on repeated passes: {hist_len}")

            # 8c (Mutant: no restart while quota is still out!).
            esc_ignores.add("app")
            menu_restarts.clear()
            screens[targets["app"]] = load_fixture_screen("app")
            one_pass(enable_fallback_switcher=False)
            check(len(menu_restarts) == 0, "never restarts while quota is still out")

            # 8d (Audit #6b): end_provider_hold_recovered turns off autonomous mode when Director's hold ends (SYRD-1038)!
            from scripts.ticket_board import autonomous_mode_ops

            autonomous_mode_ops.perform(app, "set_autonomous_mode", {"enabled": True, "reason": "test auto-off"}, caller_role="director")
            dir_hold_id = int(sql(
                "INSERT INTO ticket_board.provider_quota_holds "
                "(role, runtime, generation, pid, process_start, state, evidence, evidence_at, deadline) "
                f"VALUES ('director', 'agy', 0, {providers['director'].pid}, {providers['director'].ticks}, 'held', "
                "'{\"source\":\"agy.usage\"}'::jsonb, clock_timestamp(), clock_timestamp() + interval '1 hour') RETURNING id;"
            ).splitlines()[0])
            with nl.psycopg.connect(listener_url) as conn_auto:
                conn_auto.execute("SELECT ticket_board.end_provider_hold_recovered(%s, 'agy_usage_recovered', false)", (dir_hold_id,))
            auto_on = autonomous_mode_ops.status(app).get("enabled")
            check(auto_on is False, f"end_provider_hold_recovered delegates to end_provider_hold and disables autonomous mode: {auto_on}")

            # Switch back to synchronous reader and restore quota for remaining deterministic checks.
            gate.agy_usage_spawn = None
            gate.agy_usage_reader = agy_reader
            tracker_8.last_failed_at = None
            fake_now[0] += 960.0
            usage_mode[0] = usage_json(
                gemini_frac=1.0, gemini_reset=provider_quota.iso(fake_now[0] + 18000),
                claude_frac=1.0, claude_reset="2026-12-27T04:50:09Z",
            )
            screens[targets["app"]] = idle_screen()
            one_pass(enable_fallback_switcher=False)
            fake_now[0] += 5.0
            one_pass(enable_fallback_switcher=False)
            check(not any(h["role"] == "app" and h["state"] == "held" for h in holds_api()["holds"]),
                  "app hold cleared before 8e/8f")

            # 8e (Audit #4 / R2 #2): Menu appearing at pre_send_recheck (after claim, before send) ignoring Esc ->
            # notice is requeued by hold_delivery's `if menu_still_open:` guard and NEVER typed into the menu!
            screens[targets["app"]] = idle_screen()
            # Keep restart from clearing it (put an open execution lease in DB -> also kills Mutant: open lease!).
            sql("INSERT INTO ticket_board.execution_leases "
                "(role, child, ticket_id, pid, pgid, start_ticks, started_at, command, deadline, deadline_source) "
                "VALUES ('app', '12345:1', 'PGU-1', 12345, 12345, 1, clock_timestamp(), 'pytest', clock_timestamp() + interval '10 minutes', 'default');")
            act("PGU-1", "add_comment", "director", text="must NEVER be typed into open menu")
            sends_mark_menu = len(sends)
            keys_mark_presend = len(keys_sent)
            menu_restarts.clear()
            pre_send_hit = [0]
            orig_hold_delivery = quota_hold.hold_delivery

            def inject_menu_at_pre_send(listener, conn, nid, attempts, kind, target_role, tid, payload, phase):
                if target_role == "app" and phase == "pre_send_recheck":
                    pre_send_hit[0] += 1
                    screens[targets["app"]] = load_fixture_screen("app")
                return orig_hold_delivery(listener, conn, nid, attempts, kind, target_role, tid, payload, phase)

            quota_hold.hold_delivery = inject_menu_at_pre_send
            try:
                one_pass(enable_fallback_switcher=False)
            finally:
                quota_hold.hold_delivery = orig_hold_delivery
            check(pre_send_hit[0] >= 1, "pre_send_recheck path was actually exercised with menu appearing mid-delivery")
            check([k for r, k in keys_sent[keys_mark_presend:] if r == "app"] == ["Escape", "Escape"],
                  f"pre_send_recheck tried Escape twice on late-appearing menu: {keys_sent[keys_mark_presend:]}")
            check(len(menu_restarts) == 0, "open execution lease blocks restart")
            check(not [m for r, m in sends[sends_mark_menu:] if r == "app"],
                  f"notice NEVER typed into open menu when Esc fails at pre_send_recheck: {sends[sends_mark_menu:]}")
            sql("UPDATE ticket_board.execution_leases SET ended_at = clock_timestamp() WHERE role = 'app' AND ended_at IS NULL;")

            # 8f (Audit #5): Failed restart kills pane (capture fails -> lines is None) -> open episode STILL retries!
            dead_pane_role = [False]
            orig_tmux = tmux

            def tmux_dead(argv, **kwargs):
                argv_s = [str(part) for part in argv]
                t = plain_tmux_target(argv_s[argv_s.index("-t") + 1]) if "-t" in argv_s else ""
                if dead_pane_role[0] and t == targets["app"] and argv_s[:2] in (["tmux", "capture-pane"], ["tmux", "display-message"]):
                    raise subprocess.CalledProcessError(1, argv_s, "", "can't find pane")
                return orig_tmux(argv, **kwargs)

            gate.capture_pane_runner = tmux_dead
            gate.cursor_position_runner = tmux_dead
            dead_attempts = [0]

            def kill_then_recover(role: str) -> dict:
                dead_attempts[0] += 1
                if dead_attempts[0] == 1:
                    dead_pane_role[0] = True
                    return {"status": "failed", "role": role, "pane_killed": True, "detail": "start failed"}
                dead_pane_role[0] = False
                screens[targets[role]] = idle_screen()
                return {"status": "restarted", "role": role, "resumed_conversation": f"{role}-sess-1"}

            restart_behavior[0] = kill_then_recover
            one_pass(enable_fallback_switcher=False)
            check(dead_attempts[0] == 1 and dead_pane_role[0], "first restart failed and left pane dead")
            fake_now[0] += 10.0
            one_pass(enable_fallback_switcher=False)
            check(dead_attempts[0] == 2 and not dead_pane_role[0],
                  f"open episode retried even when pane was missing (lines is None) and recovered: {dead_attempts[0]}")
            gate.capture_pane_runner = orig_tmux
            gate.cursor_position_runner = orig_tmux
            restart_behavior[0] = None
            esc_ignores.discard("app")

            # 8g (Mutant: never start a second restart while one is running; & unique episode_id across listener restart).
            st_rec = agy_menu_recovery.state_for(gate)
            ep_a = st_rec.next_episode_id("app", 1000.0)
            fresh_state = agy_menu_recovery.AgyMenuRecoveryState()
            ep_b = fresh_state.next_episode_id("app", 2000.0)
            check(ep_a != ep_b, f"episode_id is unique across listener restarts: {ep_a} vs {ep_b}")

            class RunningChild:
                def poll(self):
                    return None

            st_rec.episodes["app"] = agy_menu_recovery.MenuEpisode(
                episode_id="app-running", kind="agy_quota_limit", first_seen_at=fake_now[0],
                esc_tries=2, child=RunningChild(),
            )
            menu_restarts.clear()
            screens[targets["app"]] = load_fixture_screen("app")
            one_pass(enable_fallback_switcher=False)
            check(len(menu_restarts) == 0, "never starts a second restart while a restart child is running")
            st_rec.episodes.pop("app", None)
            screens[targets["app"]] = idle_screen()

            # 8h (Audit #6a / R2 #4): Director on agy with menu ignoring Esc -> reaches restart step and refuses director!
            menu_restarts.clear()
            esc_ignores.add("director")
            dir_lines, _ = load_fixture_screen("app")
            screens[targets["director"]] = load_fixture_screen("app")
            keys_mark_dir = len(keys_sent)
            try:
                with nl.psycopg.connect(listener_url) as conn_d:
                    agy_menu_recovery.run_role(
                        nl.TicketBoardNotifyListener(conninfo=listener_url, project="pgu", sender=sender, activity_gate=gate.is_working),
                        conn_d, gate, "director", targets["director"], {"runtime": "agy", "pid": providers["director"].pid},
                        dir_lines, now=fake_now[0], quota_available=True, held=False,
                    )
            finally:
                screens[targets["director"]] = director_screen
                esc_ignores.discard("director")
            check([k for r, k in keys_sent[keys_mark_dir:] if r == "director"] == ["Escape", "Escape"],
                  f"director menu really ignored both Esc tries and reached restart guard: {keys_sent[keys_mark_dir:]}")
            check("director" not in menu_restarts, f"listener never restarts director: {menu_restarts}")

            # 8i (Mutant: paused role under safety refusal account hold -> 0 keys pressed!).
            from scripts.ticket_board import provider_hold_ops

            provider_hold_ops.perform(app, "hold_provider_account", {"runtime": "agy", "reason": "safety test"}, caller_role="director")
            screens[targets["app"]] = load_fixture_screen("app")
            keys_paused_mark = len(keys_sent)
            one_pass(enable_fallback_switcher=False)
            check(not [k for r, k in keys_sent[keys_paused_mark:] if r == "app"],
                  f"paused role (typing_held) gets 0 keys pressed: {keys_sent[keys_paused_mark:]}")
            provider_hold_ops.perform(app, "clear_provider_account_hold", {"runtime": "agy", "reason": "done"}, caller_role="director")
            screens[targets["app"]] = idle_screen()
        finally:
            server.shutdown()
            server.server_close()
            for p in providers.values():
                try:
                    p.stop()
                except Exception:
                    pass


def main() -> int:
    run_unit_checks()
    run_listener_scenarios()
    print(f"agy_usage_quota_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
