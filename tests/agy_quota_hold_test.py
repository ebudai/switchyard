#!/usr/bin/env python3
"""SYRD-1022 (Ask 1): detect agy quota exhaustion separately for Gemini and Claude allowances.

Live on syrd (2026-12-13), app's agy pane (Gemini 4 Neon) answered each delivery with:
    ⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in
    44h55m14s.
    Error ID: f86deb96-9495-449f-99c7-7e891278ae2a-264
and fired gemini.PreInvocation -> gemini.Stop (fullyIdle: true, with no PostInvocation on HTTP 429). The board
recorded no provider hold and kept sending notices/nudges.

Covers:
* provider_quota unit cases: relative reset parsing, agy Gemini vs Claude allowance identification (footer + model
  fallback), wrapped notice joining, Error ID stripping, cursor-on-footer support, multi-occurrence count, and
  rejection of billing/auth/transient/stale-scrollback errors;
* real ticket-board-pane-idle-hook preserving turn_process across PreInvocation -> PostInvocation -> Stop;
* real Postgres + HTTP server + TicketBoardNotifyListener + PaneActivityGate end-to-end:
  - wrapped agy Gemini quota creates a hold with absolute reset_at, limit='gemini', 1 Director alert, no nudges;
  - subsequent gemini.Stop for the same failed turn and transient capture errors never falsely recover the hold;
  - sibling agy Gemini role hitting quota seconds later coalesces (joined_hold, 0 extra Director alerts), while an
    agy Claude role hitting quota with the same reset time gets its own independent hold and separate Director alert;
  - stale process identity (wrong start_time) is ignored;
  - release after reset + grace does not renew on the old screen, renews on a fresh failure, and recovers on a normal turn.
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
from pathlib import Path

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
from scripts.ticket_board import notify_listener as nl  # noqa: E402
from scripts.ticket_board import provider_quota, quota_hold  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from tmux_target_fakes import plain_tmux_target  # noqa: E402
import fixture_processes  # noqa: E402

RULE = "─" * 106
GEMINI_FOOTER = "? for shortcuts                                                                auto · Gemini 4 Neon · high"
CLAUDE_FOOTER = "? for shortcuts                                                             auto · Claude Sonnet 5.5 · high"
PLAIN_FOOTER = "? for shortcuts"
HOOK = ROOT / "scripts/ticket-board-pane-idle-hook"
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def agy_screen(body: list[str], *, footer: str = GEMINI_FOOTER) -> tuple[list[str], int, int]:
    """Build a realistic agy screen; returns (lines, prompt_row, footer_row)."""
    lines = ["  Previous response.", ""] + list(body) + [RULE, ">", RULE, footer]
    return lines, len(lines) - 3, len(lines) - 1


def run_unit_checks() -> None:
    t0 = 1_797_182_232.0  # 2026-12-13T16:17:12Z

    # 1. Relative reset duration parsing.
    check(provider_quota.parse_relative_reset("Resets in 44h55m14s.", t0) == t0 + 44 * 3600 + 55 * 60 + 14,
          "parses 44h55m14s")
    check(provider_quota.parse_relative_reset("it resets in 2d1h30m", t0) == t0 + 2 * 86400 + 3600 + 30 * 60,
          "parses 2d1h30m")
    check(provider_quota.parse_relative_reset("Try again in 5m 12s", t0) == t0 + 5 * 60 + 12,
          "parses spaced 'try again in 5m 12s'")
    check(provider_quota.parse_relative_reset("Resets in 30s.", t0) == t0 + 30, "parses 30s")
    check(provider_quota.parse_relative_reset("Resets in 0s.", t0) is None, "zero duration -> None")
    check(provider_quota.parse_relative_reset("Please try again later.", t0) is None, "no duration -> None")

    # 2. Allowance identification (Gemini vs Claude, footer first then declared model fallback).
    check(provider_quota.agy_allowance([RULE, ">", RULE, GEMINI_FOOTER]) == "gemini", "Gemini footer -> gemini")
    check(provider_quota.agy_allowance([RULE, ">", RULE, CLAUDE_FOOTER]) == "claude", "Claude footer -> claude")
    check(provider_quota.agy_allowance([RULE, ">", RULE, "? for shortcuts   auto · Orchestrator (Neon)"]) == "gemini",
          "Orchestrator footer -> gemini")
    check(provider_quota.agy_allowance([RULE, ">", RULE, PLAIN_FOOTER], model="claude-opus-5-5-high") == "claude",
          "plain footer falls back to declared claude model")
    check(provider_quota.agy_allowance([RULE, ">", RULE, PLAIN_FOOTER], model="gemini-4-neon-high") == "gemini",
          "plain footer falls back to declared gemini model")
    check(provider_quota.agy_allowance([RULE, ">", RULE, PLAIN_FOOTER]) == "", "unknown footer + no model -> ''")

    # 3. Exact wrapped live evidence (SYRD-1022 Director comment), both cursor on '>' and cursor on footer.
    wrapped = [
        "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in",
        "44h55m14s.",
        "Error ID: f86deb96-9495-449f-99c7-7e891278ae2a-264",
    ]
    lines, p_row, f_row = agy_screen(wrapped, footer=GEMINI_FOOTER)
    got = provider_quota.agy_quota(lines, p_row, observed=t0)
    check(got is not None and got["kind"] == "quota" and got["limit"] == "gemini"
          and got["reset_at"] == t0 + 44 * 3600 + 55 * 60 + 14 and got["count"] == 1
          and got["message"] == "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 44h55m14s."
          and "Error ID" not in got["message"],
          f"exact live wrapped agy Gemini quota parsed cleanly: {got}")
    got_footer_cursor = provider_quota.agy_quota(lines, f_row, observed=t0)
    check(got_footer_cursor == got, f"cursor parked on footer still detects agy quota: {got_footer_cursor}")

    # Claude allowance on agy.
    c_lines, cp_row, _ = agy_screen(wrapped, footer=CLAUDE_FOOTER)
    got_c = provider_quota.agy_quota(c_lines, cp_row, observed=t0)
    check(got_c is not None and got_c["limit"] == "claude", f"agy Claude allowance tagged 'claude': {got_c}")

    # Alternate agy quota formats (with and without reset time, and multi-block count).
    alt_lines, ap_row, _ = agy_screen([
        "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in",
        "44h55m14s.",
        "Error ID: err-1",
        "",
        "⚠ The limit for this account is used up; it resets in 1h30m.",
    ])
    got_alt = provider_quota.agy_quota(alt_lines, ap_row, observed=t0)
    check(got_alt is not None and got_alt["count"] == 2 and got_alt["reset_at"] == t0 + 5400,
          f"alternate agy quota phrasing and multi-block count: {got_alt}")

    no_reset_lines, nr_row, _ = agy_screen([
        "⚠ Quota exhausted. Please upgrade your subscription to increase your limits.",
    ])
    got_nr = provider_quota.agy_quota(no_reset_lines, nr_row, observed=t0)
    check(got_nr is not None and got_nr["kind"] == "quota" and got_nr["reset_at"] is None,
          f"quota exhausted without reset duration yields reset_at=None: {got_nr}")

    # Real agy 1.5.30 offline 429 capture (column-0 `⚠ `, continuation, and `Error ID:`).
    real_429, r429_row, _ = agy_screen([
        "⚠ RESOURCE_EXHAUSTED (code 429): Individual quota reached. Please upgrade your subscription to",
        "increase your limits. Resets in 44h55m14s.",
        "Error ID: 3167f7a6-e40c-4324-a243-725be3be85ed-1",
    ], footer=GEMINI_FOOTER)
    got_real = provider_quota.agy_quota(real_429, r429_row, observed=t0)
    check(got_real is not None and got_real["kind"] == "quota" and got_real["count"] == 1
          and got_real["reset_at"] == t0 + 44 * 3600 + 55 * 60 + 14 and "Error ID" not in got_real["message"],
          f"real agy 1.5.30 column-0 429 capture detected cleanly: {got_real}")

    # 4. Negative cases: normal reply after earlier quota error, non-`⚠` reply quoting the quota notice,
    # indented `⚠` quotes inside replies (2-space paragraph & 4-space code block as real agy 1.5.30 draws them),
    # billing, auth, 502, non-agy prompt.
    recovered_lines, rec_row, _ = agy_screen(wrapped + ["", "  All tests passed after retry."])
    check(provider_quota.agy_quota(recovered_lines, rec_row, observed=t0) is None,
          "normal response after an older quota error is not a current quota failure")

    quoted_reply, q_row, _ = agy_screen([
        "  The live pane showed: Individual quota reached. Please upgrade your subscription to increase your",
        "  limits. Resets in 44h55m14s.",
    ], footer=GEMINI_FOOTER)
    check(provider_quota.agy_quota(quoted_reply, q_row, observed=t0) is None,
          "a non-'⚠' model reply quoting the quota notice directly above the composer must not hold the role")

    # SYRD-1026: indented `⚠` quotes inside a reply (4-space code block and 2-space paragraph as agy 1.5.30 renders them).
    indented_code_quote, icq_row, _ = agy_screen([
        "  Quoted code block:",
        "",
        "    ⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in",
        "    44h55m14s.",
        "    Error ID: f86deb96-9495-449f-99c7-7e891278ae2a-264",
    ], footer=GEMINI_FOOTER)
    check(provider_quota.agy_quota(indented_code_quote, icq_row, observed=t0) is None,
          "a 4-space indented '⚠' quote inside a reply must not trigger a quota hold")

    indented_para_quote, ipq_row, _ = agy_screen([
        "  Quoted plain paragraph:",
        "",
        "  ⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in",
        "  44h55m14s.",
    ], footer=GEMINI_FOOTER)
    check(provider_quota.agy_quota(indented_para_quote, ipq_row, observed=t0) is None,
          "a 2-space indented '⚠' quote inside a reply must not trigger a quota hold")

    # SYRD-1026: an earlier indented `⚠` quote in scrollback must not inflate `_count_agy_quota_blocks`!
    mixed_count_lines, mc_row, _ = agy_screen([
        "  Quoted earlier:",
        "",
        "    ⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in",
        "    44h55m14s.",
        "    Error ID: f86deb96-9495-449f-99c7-7e891278ae2a-264",
        "",
        "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in",
        "10m.",
        "Error ID: real-1",
    ], footer=GEMINI_FOOTER)
    got_mixed = provider_quota.agy_quota(mixed_count_lines, mc_row, observed=t0)
    check(got_mixed is not None and got_mixed["count"] == 1,
          f"earlier indented '⚠' quote must not be counted by _count_agy_quota_blocks: {got_mixed}")

    # SYRD-1026 mutant pin: restoring `.lstrip()` in `agy_quota` or `_count_agy_quota_blocks` MUST break these checks!
    pq_src = (ROOT / "scripts/ticket_board/provider_quota.py").read_text(encoding="utf-8")
    m_main = pq_src.replace(
        "if not block or not block[0].startswith(_AGY_EVENT_MARK):",
        "if not block or not block[0].lstrip().startswith(_AGY_EVENT_MARK):",
        1,
    )
    check(m_main != pq_src, "SYRD-1026 mutant target present in agy_quota")
    ns_main: dict[str, object] = {"__name__": provider_quota.__name__, "__package__": provider_quota.__package__}
    exec(compile(m_main, "provider_quota_lstrip_mutant", "exec"), ns_main)
    check(ns_main["agy_quota"](indented_code_quote, icq_row, observed=t0) is not None,
          "restoring lstrip() in agy_quota would falsely flag the indented quote (mutant killed)")

    m_count = pq_src.replace(
        "if line.startswith(_AGY_EVENT_MARK):",
        "if line.lstrip().startswith(_AGY_EVENT_MARK):",
        1,
    )
    check(m_count != pq_src, "SYRD-1026 mutant target present in _count_agy_quota_blocks")
    ns_count: dict[str, object] = {"__name__": provider_quota.__name__, "__package__": provider_quota.__package__}
    exec(compile(m_count, "provider_quota_count_lstrip_mutant", "exec"), ns_count)
    mut_mixed = ns_count["agy_quota"](mixed_count_lines, mc_row, observed=t0)
    check(mut_mixed is not None and mut_mixed["count"] == 2,
          f"restoring lstrip() in _count_agy_quota_blocks would miscount indented quote as 2 (mutant killed): {mut_mixed}")

    for label, msg in (
        ("billing", "⚠ Quota exhausted. Increase your limits by adding AI credits to your billing account."),
        ("auth", "⚠ Unauthenticated. Please sign in to continue."),
        ("502", "⚠ 502 bad gateway: transport error."),
        ("generic warning", "⚠ Warning: config file missing."),
    ):
        neg_lines, neg_row, _ = agy_screen([msg])
        check(provider_quota.agy_quota(neg_lines, neg_row, observed=t0) is None,
              f"non-quota warning ({label}) must not trigger quota hold")

    check(provider_quota.agy_quota(["no prompt here", "⚠ Individual quota reached. Resets in 10m."], 1, observed=t0) is None,
          "non-agy screen without '>' prompt returns None")


def run_end_to_end_checks() -> None:
    os.environ[quota_hold.GRACE_ENV] = "1.0"
    os.environ[quota_hold.RECHECK_ENV] = "4.0"
    with temporary_cluster(prefix="syrd1022-", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd1022.") as tmp:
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
                with urllib.request.urlopen(base + "/api/provider-holds", timeout=120) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            doc = workflow(ROOT)
            for r in doc["roles"]:
                if r["name"] in ("main", "app", "ops"):
                    r["runtime"] = "agy"
                elif r["name"] == "perf":
                    r["active"] = True
                    r["runtime"] = "agy"
                    r["target"] = "pgu-perf:0.0"
            for st in doc["stages"]:
                if st["name"] == "in_progress" and "perf" not in st["owners"]:
                    st["owners"].append("perf")
            for tr in doc["transitions"]:
                if tr["from"] == "in_progress" and "main" in tr["actors"] and "perf" not in tr["actors"]:
                    tr["actors"].append("perf")
            app.apply_workflow(doc, expected_revision=0, dry_run=False, caller_role="director")

            state_dir = Path(tmp) / "state"
            sess_dir = Path(tmp) / "sessions"
            store = nl.PaneHookStateStore(state_dir)
            roles = ("director", "main", "app", "ops", "perf")
            targets = {r: f"pgu-{r}:0.0" for r in roles}
            runtimes = {"director": "claude", "main": "agy", "app": "agy", "ops": "agy", "perf": "agy"}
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

            # Verify real ticket-board-pane-idle-hook carries turn_process across PreInvocation -> Stop and PostInvocation!
            for role in ("main", "app", "ops", "perf"):
                run_hook(role, "idle", "gemini.SessionStart", {"session_id": f"{role}-sess-1"})
            run_hook("app", "busy", "gemini.PreInvocation")
            run_hook("app", "idle", "gemini.Stop", {"fullyIdle": True})
            st_post = store.read(targets["app"])
            check(st_post is not None and isinstance(st_post.turn_process, dict)
                  and st_post.turn_process.get("pane_pid") == providers["app"].pid
                  and st_post.turn_process.get("pane_start_time") == providers["app"].ticks,
                  f"real hook carries turn_process onto gemini.Stop: {st_post}")

            # Screens per pane; capture_fail can simulate transient tmux capture errors.
            idle_gemini = agy_screen([], footer=GEMINI_FOOTER)
            idle_claude = agy_screen([], footer=CLAUDE_FOOTER)
            director_screen = (["", RULE, "❯\xa0", RULE, "  ? for shortcuts"], 2, 4)
            screens: dict[str, tuple[list[str], int, int]] = {
                targets["director"]: director_screen,
                targets["main"]: idle_gemini,
                targets["app"]: idle_gemini,
                targets["ops"]: idle_claude,
                targets["perf"]: idle_gemini,
            }
            capture_fail: set[str] = set()

            def tmux(argv, **_kwargs):
                argv = [str(part) for part in argv]
                target = plain_tmux_target(argv[argv.index("-t") + 1]) if "-t" in argv else ""
                if target in capture_fail and argv[:2] == ["tmux", "capture-pane"]:
                    raise subprocess.CalledProcessError(1, argv, "", "transient capture failure")
                rows, p_row, _f_row = screens[target]
                if argv[:2] == ["tmux", "capture-pane"]:
                    return subprocess.CompletedProcess(argv, 0, "\n".join(rows) + "\n", "")
                if argv[:2] == ["tmux", "display-message"]:
                    if "cursor_x" in argv[-1]:
                        return subprocess.CompletedProcess(argv, 0, f"2 {p_row} {len(rows)}\n", "")
                    if argv[-1] == "#{pane_pid}":
                        role = next(r for r, t in targets.items() if t == target)
                        return subprocess.CompletedProcess(argv, 0, f"{providers[role].pid}\n", "")
                    return subprocess.CompletedProcess(argv, 0, "0\n", "")
                raise AssertionError(f"unexpected tmux call {argv}")

            gate = nl.PaneActivityGate(
                state_store=store, client_activity_runner=tmux, cursor_position_runner=tmux,
                capture_pane_runner=tmux, pane_pid_runner=tmux, process_table_reader=lambda: (),
                sleeper=lambda _s: None, director_startup_hold_seconds=0, role_runtimes=runtimes,
            )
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

            def one_pass() -> None:
                listener = nl.TicketBoardNotifyListener(
                    conninfo=listener_url, project="pgu", sender=sender, activity_gate=gate.is_working,
                    target_exists=lambda _t: True, poll_seconds=0, submission_confirm_seconds=0.2,
                    submission_poll_seconds=0.05,
                )
                listener.delivery_submitter = lambda _t: None
                listener.unresolved_turn_grace_seconds = 3600
                listener.listen_once(max_notifications=50)

            for tid, role in (("PGU-1", "app"), ("PGU-2", "main"), ("PGU-3", "ops"), ("PGU-4", "perf")):
                fixture.seed_postgres_ticket(admin, tid, title=tid, state="analysis", assignee="director", commit_exempt=True)
                act(tid, "route", "director", state="in_progress", assignee=role)

            # Deliver initial assignments cleanly while quota is available.
            one_pass()
            one_pass()
            mark = len(sends)

            def resets_in(later: float = 0.0) -> str:
                """The time left to app's reset, as agy writes it, plus `later` seconds: a sibling's screen that names
                the same moment however long the steps before it took (SYRD-1336)."""
                left = sql("SELECT ceil(extract(epoch FROM reset_at - clock_timestamp()))::int "
                           "FROM ticket_board.provider_quota_holds WHERE role = 'app' AND state = 'held';")
                minutes, seconds = divmod(int(left) + int(later), 60)
                return f"{minutes}m{seconds}s."

            # === Scenario A: app (agy, Gemini) hits wrapped 429 quota: real agy fires PreInvocation -> Stop (no PostInvocation) ===
            asked_at = time.time()
            run_hook("app", "busy", "gemini.PreInvocation")
            screens[targets["app"]] = agy_screen([
                "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in",
                "60m0s.",
                "Error ID: f86deb96-9495-449f-99c7-7e891278ae2a-264",
            ], footer=GEMINI_FOOTER)
            run_hook("app", "idle", "gemini.Stop", {"fullyIdle": True})
            st_stop = store.read(targets["app"])
            check(quota_hold.facts_for(st_stop, runtime="agy")["normal_end_at"]
                  == provider_quota.iso(st_stop.turn_started_at),
                  "agy facts_for keys normal_end_at on turn_started_at so Stop after PostInvocation cannot exceed evidence_at")
            one_pass()
            one_pass()

            app_holds = [h for h in holds_api()["holds"] if h["role"] == "app"]
            check(len(app_holds) == 1 and app_holds[0]["state"] == "held" and app_holds[0]["runtime"] == "agy"
                  and app_holds[0]["limit"] == "gemini" and app_holds[0]["source"] == "agy.screen"
                  and app_holds[0]["reset_at"] is not None and app_holds[0]["recheck"] is False,
                  f"app agy Gemini hold recorded with absolute reset_at: {app_holds}")
            # SYRD-1336: when it is released is checked here, as recorded; Scenario D moves the deadline rather than
            # waiting for it. The reset is the hour the screen named, and the deadline one grace (1 s) after it.
            grace, reset_at = (float(value) for value in sql(
                "SELECT extract(epoch FROM deadline - reset_at) || ' ' || extract(epoch FROM reset_at) "
                "FROM ticket_board.provider_quota_holds WHERE role = 'app' AND state = 'held';").split())
            check(grace == 1.0 and asked_at + 3600 - 1 <= reset_at <= time.time() + 3600 + 1,
                  f"app's hold ends one grace after the reset the screen named: deadline - reset_at = {grace} s, "
                  f"reset_at {reset_at - asked_at:.0f} s after the turn began")
            dir_alerts = [m for r, m in sends[mark:] if r == "director"]
            check(len(dir_alerts) == 1 and "app's agy account is out of quota (gemini)" in dir_alerts[0]
                  and "Individual quota reached" in dir_alerts[0],
                  f"Director alerted once naming agy (gemini): {dir_alerts}")

            # A second Stop/PostInvocation arriving slightly later for the SAME failed turn must NOT recover the hold!
            run_hook("app", "idle", "gemini.PostInvocation")
            one_pass()
            app_hold_after_stop = [h for h in holds_api()["holds"] if h["role"] == "app"][0]
            check(app_hold_after_stop["state"] == "held",
                  f"later idle hook for same failed turn must keep hold standing: {app_hold_after_stop}")

            # Transient capture-pane failure while held must NOT recover the hold!
            capture_fail.add(targets["app"])
            one_pass()
            capture_fail.discard(targets["app"])
            app_hold_after_err = [h for h in holds_api()["holds"] if h["role"] == "app"][0]
            check(app_hold_after_err["state"] == "held",
                  f"transient capture failure must keep hold standing: {app_hold_after_err}")

            # === Scenario B: sibling coalescing (< 60s, same limit), separate allowance (claude), and outside 60s window ===
            # main (agy, Gemini, PostInvocation path) hits quota later, naming a reset 30 s after app's -> inside the 60 s
            # window & limit='gemini' -> coalesces!
            run_hook("main", "busy", "gemini.PreInvocation")
            screens[targets["main"]] = agy_screen([
                "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in",
                resets_in(30),
                "Error ID: main-err-1",
            ], footer=GEMINI_FOOTER)
            run_hook("main", "idle", "gemini.PostInvocation")
            one_pass()
            one_pass()

            main_hold = [h for h in holds_api()["holds"] if h["role"] == "main"][0]
            check(main_hold["state"] == "held" and main_hold["limit"] == "gemini"
                  and main_hold["joined_hold"] == app_holds[0]["id"],
                  f"sibling agy Gemini role joins app's hold: {main_hold}")
            dir_alerts_after_main = [m for r, m in sends[mark:] if r == "director"]
            check(len(dir_alerts_after_main) == 1,
                  f"sibling agy Gemini hold emits NO duplicate Director alert: {dir_alerts_after_main}")

            # ops (agy, Claude, Stop path) hits quota with the SAME reset -> DIFFERENT allowance (limit='claude') -> own alert!
            run_hook("ops", "busy", "gemini.PreInvocation")
            screens[targets["ops"]] = agy_screen([
                "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in",
                resets_in(),
                "Error ID: ops-err-1",
            ], footer=CLAUDE_FOOTER)
            run_hook("ops", "idle", "gemini.Stop", {"fullyIdle": True})
            one_pass()
            one_pass()

            ops_hold = [h for h in holds_api()["holds"] if h["role"] == "ops"][0]
            check(ops_hold["state"] == "held" and ops_hold["limit"] == "claude" and ops_hold["joined_hold"] is None,
                  f"agy Claude allowance is tracked separately (joined_hold=None): {ops_hold}")
            dir_alerts_after_ops = [m for r, m in sends[mark:] if r == "director"]
            check(len(dir_alerts_after_ops) == 2 and "ops's agy account is out of quota (claude)" in dir_alerts_after_ops[1],
                  f"agy Claude allowance sends its own Director alert: {dir_alerts_after_ops}")

            # SYRD-1336: a slow computer's pause. The first reset here was 4 s away, so a pass after such a pause ended
            # app's hold and sent its recheck before the scenario that fails it was ready.
            time.sleep(6.0)

            # perf (agy, Gemini, Stop path) hits quota with a reset 5 minutes after app's (outside the 60s window, e.g. another account)
            # -> MUST NOT join app's hold and MUST emit its own Director alert!
            run_hook("perf", "busy", "gemini.PreInvocation")
            screens[targets["perf"]] = agy_screen([
                "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in",
                resets_in(300),
                "Error ID: perf-err-1",
            ], footer=GEMINI_FOOTER)
            run_hook("perf", "idle", "gemini.Stop", {"fullyIdle": True})
            one_pass()
            one_pass()

            perf_hold = [h for h in holds_api()["holds"] if h["role"] == "perf"][0]
            check(perf_hold["state"] == "held" and perf_hold["limit"] == "gemini" and perf_hold["joined_hold"] is None,
                  f"agy Gemini hold with reset 10m apart (> 60s) must NOT coalesce into app's hold: {perf_hold}")
            dir_alerts_after_perf = [m for r, m in sends[mark:] if r == "director"]
            check(len(dir_alerts_after_perf) == 3 and "perf's agy account is out of quota (gemini)" in dir_alerts_after_perf[2],
                  f"agy Gemini role outside 60s reset window gets its own Director alert: {dir_alerts_after_perf}")

            # === Scenario C: wrong/stale turn_process (predecessor pid) produces no evidence ===
            st_bad = store.read(targets["app"])
            bad_reg = {"runtime": "agy", "generation": 0, "pid": providers["app"].pid,
                       "start_time": providers["app"].ticks + 999}
            check(quota_hold.evidence_for(gate, "app", targets["app"], st_bad, bad_reg) is None,
                  "stale/mismatched turn_process start_time is ignored")

            # === Scenario D: release after reset+grace, no premature renew on old screen, renew on fresh fail, recover on normal turn ===
            # app's reset and grace pass: its deadline is moved to now rather than waited for.
            sql("UPDATE ticket_board.provider_quota_holds SET deadline = clock_timestamp() "
                "WHERE role = 'app' AND state = 'held';")
            # First pass releases app's hold and queues recheck (and old screen count=1 must NOT renew before recheck!).
            sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                "WHERE dead_lettered_at IS NULL;")
            # Make app's second turn ALSO fail with a second quota block (count=2)
            orig_sender = sender
            app_rechecks = 0

            def sender_fail_recheck(target: str, message: str) -> dict:
                nonlocal app_rechecks
                if target == targets["app"] and "quota should have reset" in message:
                    app_rechecks += 1
                    sends.append(("app", message))
                    run_hook("app", "busy", "gemini.PreInvocation")
                    screens[targets["app"]] = agy_screen([
                        "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in",
                        "60m0s.",
                        "Error ID: f86deb96-9495-449f-99c7-7e891278ae2a-264",
                        "",
                        "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in",
                        "10m.",
                        "Error ID: f86deb96-9495-449f-99c7-7e891278ae2a-265",
                    ], footer=GEMINI_FOOTER)
                    run_hook("app", "idle", "gemini.Stop", {"fullyIdle": True})
                    return {}
                return orig_sender(target, message)

            sender = sender_fail_recheck
            one_pass()
            one_pass()
            app_renewed = [h for h in holds_api()["holds"] if h["role"] == "app"][0]
            check(app_rechecks == 1 and app_renewed["state"] == "held" and app_renewed["renewals"] == 1,
                  f"recheck failed afresh -> hold renewed (renewals=1): rechecks={app_rechecks}, hold={app_renewed}")

            # Now a normal turn runs; while capture-pane transiently fails right after it, the hold does NOT end
            # prematurely; once capture-pane succeeds and confirms no quota error, it ends as 'recovered'!
            run_hook("app", "busy", "gemini.PreInvocation")
            screens[targets["app"]] = agy_screen(["  Implemented the fix and ran tests."], footer=GEMINI_FOOTER)
            run_hook("app", "idle", "gemini.PostInvocation")
            capture_fail.add(targets["app"])
            one_pass()
            app_still_held = [h for h in holds_api()["holds"] if h["role"] == "app"][0]
            check(app_still_held["state"] == "held",
                  f"unreadable screen right after a later turn must not prematurely recover the hold: {app_still_held}")
            capture_fail.discard(targets["app"])
            one_pass()
            app_recovered = [h for h in holds_api()["holds"] if h["role"] == "app"][0]
            check(app_recovered["state"] == "ended" and app_recovered["end_reason"] == "recovered",
                  f"normal agy turn ends the hold as recovered: {app_recovered}")

            # Scenario E (SYRD-1026): a model reply ending with an indented `⚠` quote of the quota notice
            # (4 spaces, as agy 1.5.30 draws code blocks) must NOT set a provider hold on the role!
            run_hook("app", "busy", "gemini.PreInvocation")
            screens[targets["app"]] = agy_screen([
                "  ✦ The live pane previously showed:",
                "",
                "    ⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in",
                "    44h55m14s.",
                "    Error ID: f86deb96-9495-449f-99c7-7e891278ae2a-264",
            ], footer=GEMINI_FOOTER)
            run_hook("app", "idle", "gemini.Stop", {"fullyIdle": True})
            one_pass()
            app_holds_after_quote = [h for h in holds_api()["holds"] if h["role"] == "app" and h["state"] == "held"]
            check(not app_holds_after_quote,
                  f"indented '⚠' quote inside an agy reply must not hold the role: {app_holds_after_quote}")
        finally:
            server.shutdown()
            server.server_close()
            for p in providers.values():
                try:
                    p.stop()
                except Exception:  # noqa: BLE001
                    pass


def main() -> int:
    run_unit_checks()
    run_end_to_end_checks()
    print(f"agy_quota_hold_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
