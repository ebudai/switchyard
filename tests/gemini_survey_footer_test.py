#!/usr/bin/env python3
"""SYRD-1021: Gemini CLI / agy footer '? for shortcuts' is not an unsent draft, and its feedback survey is a known blocker.

Live on sapi (2026-12-12): sapi-main:0.0 (agy / Gemini 4 Neon) held a notice for 6+ minutes across 8 attempts and
alerted the Director: 'behind an unsent draft that has not changed in that time: 15 characters, "? for shortcuts"'.
The input box (`>`) was empty; above it sat agy's feedback survey ("How's the CLI experience so far? Help us improve:
[1] Good [2] Fine [3] Bad [0] Skip"), and "? for shortcuts" was the CLI's own idle footer below the input box.

Covers:
* `pane_composer` unit cases: idle agy/Gemini/Codex footer hints (`? for shortcuts`, right-aligned status, Codex
  `← for agents · ? for shortcuts`) with cursor on or below the footer never read as composing/draft, while a real
  draft inside the closed composer above the footer (or a prompted `> ? for shortcuts`) is still protected;
* `provider_prompt.open_prompt` unit cases: live single-line, wrapped, and boxed feedback surveys in the bottom chrome
  return `feedback_survey`, while prose/quoted/diff/scrollback mentions return `None`;
* real `PaneActivityGate` + real Postgres board + real `TicketBoardNotifyListener` end-to-end: the survey holds the
  notice under `provider_prompt:feedback_survey` (zero `composer_hold` episodes, never typed), alerts the Director
  naming the survey and `0 (Skip)` (never `"unsent draft"` or `"? for shortcuts"`), and delivers cleanly once the
  survey closes -- even if the cursor remains on the `? for shortcuts` footer.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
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
from scripts.ticket_board import pane_composer, provider_prompt  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from tmux_target_fakes import plain_tmux_target  # noqa: E402

RULE = "─" * 106
SURVEY_LINE = "How's the CLI experience so far? Help us improve: [1] Good [2] Fine [3] Bad [0] Skip"
AGY_FOOTER = "? for shortcuts                                                                auto · Gemini 4 Neon · high"
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def agy_screen(*, prompt_text: str = "", survey: list[str] | None = None,
               footer: str = AGY_FOOTER, prefix: list[str] | None = None,
               trailing_blank: bool = False) -> tuple[list[str], int, int]:
    """Build a realistic agy / Gemini 4 Neon screen; returns (lines, prompt_row, footer_row)."""
    lines = list(prefix or ["  Previous response finished cleanly.", ""])
    if survey:
        lines.extend(survey)
    lines.append(RULE)
    prompt_row = len(lines)
    lines.append(f"> {prompt_text}" if prompt_text else ">")
    lines.append(RULE)
    footer_row = len(lines)
    lines.append(footer)
    if trailing_blank:
        lines.append("")
    return lines, prompt_row, footer_row


def run_unit_checks() -> None:
    # 1. Idle agy screen: cursor in prompt, on '? for shortcuts' at x=15 (the exact 15-char sapi bug),
    # at end of full footer, or on a trailing blank row below an indented footer.
    lines, p_row, f_row = agy_screen()
    for label, cx, cy in (
        ("cursor at empty prompt", 2, p_row),
        ("cursor right after '? for shortcuts' (x=15)", 15, f_row),
        ("cursor at end of full agy footer", len(AGY_FOOTER), f_row),
        ("cursor mid-footer", 7, f_row),
    ):
        check(pane_composer.composing(lines, cx, cy) is False, f"{label}: composing must be False")
        check(pane_composer.composer_text(lines, cx, cy) == "",
              f"{label}: composer_text must be empty, got {pane_composer.composer_text(lines, cx, cy)!r}")
        check(pane_composer.verdict("\n".join(lines) + "\n", cx, cy) == "empty", f"{label}: verdict must be empty")

    indented, _, f_ind = agy_screen(footer="  ? for shortcuts", trailing_blank=True)
    check(pane_composer.composing(indented, 0, f_ind + 1) is False,
          "cursor on blank row below indented '? for shortcuts' must not read footer as draft")
    check(pane_composer.composer_text(indented, 0, f_ind + 1) == "",
          f"composer_text below indented footer must be empty: {pane_composer.composer_text(indented, 0, f_ind + 1)!r}")

    codex_footer = ["  Done.", "› ", "  ← for agents · ? for shortcuts"]
    check(pane_composer.composing(codex_footer, len(codex_footer[2]), 2) is False
          and pane_composer.composer_text(codex_footer, len(codex_footer[2]), 2) == "",
          "Codex footer '← for agents · ? for shortcuts' is not a draft")

    unruled_agy = ["  Done.", ">", "? for shortcuts"]
    check(pane_composer.composing(unruled_agy, 15, 2) is False
          and pane_composer.composer_text(unruled_agy, 15, 2) == "",
          "unruled '? for shortcuts' footer is not a draft")

    # 2. Real drafts remain protected on EVERY composer shape even when the cursor sits on/below the footer.
    draft_lines, dp_row, df_row = agy_screen(prompt_text="fix the flaky test")
    check(pane_composer.composing(draft_lines, 20, dp_row) is True
          and pane_composer.composer_text(draft_lines, 20, dp_row) == "fix the flaky test",
          "real draft in '>' composer with cursor in prompt is detected")
    check(pane_composer.composing(draft_lines, 15, df_row) is True
          and pane_composer.composer_text(draft_lines, 15, df_row) == "fix the flaky test"
          and pane_composer.verdict("\n".join(draft_lines) + "\n", 15, df_row) == "draft",
          "real draft in closed composer above footer is still detected and never misread as '? for shortcuts'")

    draft_gap = [RULE, "> fix the flaky test", RULE, "", "? for shortcuts"]
    check(pane_composer.composing(draft_gap, 15, 4) is True
          and pane_composer.composer_text(draft_gap, 15, 4) == "fix the flaky test"
          and pane_composer.verdict("\n".join(draft_gap) + "\n", 15, 4) == "draft",
          "real draft in ruled composer with gap row above footer is detected")

    draft_trailing, _, dt_row = agy_screen(prompt_text="fix the flaky test", footer="  ? for shortcuts", trailing_blank=True)
    check(pane_composer.composing(draft_trailing, 0, dt_row + 1) is True
          and pane_composer.composer_text(draft_trailing, 0, dt_row + 1) == "fix the flaky test",
          "real draft in ruled composer above footer still detected when cursor sits on trailing blank row")

    codex_draft = ["  Done.", "› fix the flaky test", "  ← for agents · ? for shortcuts"]
    check(pane_composer.composing(codex_draft, len(codex_draft[2]), 2) is True
          and pane_composer.composer_text(codex_draft, len(codex_draft[2]), 2) == "fix the flaky test"
          and pane_composer.verdict("\n".join(codex_draft) + "\n", len(codex_draft[2]), 2) == "draft",
          "Codex unruled draft above footer is protected, never read as empty")

    unruled_draft = ["  Done.", "> fix the flaky test", "? for shortcuts"]
    check(pane_composer.composing(unruled_draft, 15, 2) is True
          and pane_composer.composer_text(unruled_draft, 15, 2) == "fix the flaky test"
          and pane_composer.verdict("\n".join(unruled_draft) + "\n", 15, 2) == "draft",
          "unruled '>' draft above '? for shortcuts' footer is protected, never read as empty")

    unruled_multi = ["  Done.", "› first line", "  second line", "  ← for agents · ? for shortcuts"]
    check(pane_composer.composing(unruled_multi, len(unruled_multi[3]), 3) is True
          and pane_composer.composer_text(unruled_multi, len(unruled_multi[3]), 3) == "first line\nsecond line",
          "unruled multiline draft above footer is protected")

    boxed_draft = ["  Done.", "╭──────────────────────────╮", "│ > fix the flaky test     │",
                   "╰──────────────────────────╯", "? for shortcuts"]
    check(pane_composer.composing(boxed_draft, 15, 4) is True
          and pane_composer.composer_text(boxed_draft, 15, 4) == "fix the flaky test"
          and pane_composer.verdict("\n".join(boxed_draft) + "\n", 15, 4) == "draft",
          "boxed composer draft above '? for shortcuts' footer is protected, never read as empty")

    boxed_empty = ["  Done.", "╭──────────────────────────╮", "│ >                        │",
                   "╰──────────────────────────╯", "? for shortcuts"]
    check(pane_composer.composing(boxed_empty, 15, 4) is False
          and pane_composer.composer_text(boxed_empty, 15, 4) == ""
          and pane_composer.verdict("\n".join(boxed_empty) + "\n", 15, 4) == "empty",
          "empty boxed composer above '? for shortcuts' footer reads empty")

    copilot_draft = ["╻" + "▄" * 50, "┃ fix the flaky test", "╹" + "▀" * 50, "? for shortcuts"]
    check(pane_composer.composing(copilot_draft, 15, 3) is True
          and pane_composer.composer_text(copilot_draft, 15, 3) == "fix the flaky test",
          "Copilot filled input box draft above footer is protected")
    copilot_empty = ["╻" + "▄" * 50, "┃ ", "╹" + "▀" * 50, "? for shortcuts"]
    check(pane_composer.composing(copilot_empty, 15, 3) is False
          and pane_composer.composer_text(copilot_empty, 15, 3) == "",
          "empty Copilot filled input box above footer reads empty")

    unknown_above = ["  some arbitrary output", "? for shortcuts"]
    check(pane_composer.composing(unknown_above, 15, 1) is True
          and pane_composer.verdict("\n".join(unknown_above) + "\n", 15, 1) == "draft",
          "unrecognised shape above '? for shortcuts' fails closed conservatively (never empty)")

    literal_lines, lp_row, _ = agy_screen(prompt_text="? for shortcuts")
    check(pane_composer.composing(literal_lines, 17, lp_row) is True
          and pane_composer.composer_text(literal_lines, 17, lp_row) == "? for shortcuts",
          "prompted '> ? for shortcuts' typed by a human still reads as a real draft")

    literal_suffix = ["", "> ", "> check · ? for shortcuts"]
    check(pane_composer.composing(literal_suffix, 25, 2) is True
          and pane_composer.composer_text(literal_suffix, 25, 2) == "check · ? for shortcuts",
          "prompted line ending with '· ? for shortcuts' still reads as a real draft even under an empty prompt")

    non_footer = [RULE, ">", RULE, "? for shortcuts?"]
    check(pane_composer.composing(non_footer, len(non_footer[3]), 3) is True,
          "'? for shortcuts?' with trailing non-whitespace is not treated as a footer hint")

    # 3. provider_prompt.open_prompt detects live feedback surveys (single-line, wrapped, boxed).
    live_single, _, _ = agy_screen(survey=[SURVEY_LINE])
    got = provider_prompt.open_prompt(live_single)
    check(got is not None and got.kind == "feedback_survey"
          and got.options == ("[1] Good", "[2] Fine", "[3] Bad", "[0] Skip"),
          f"single-line feedback survey detected: {got}")

    live_wrapped, _, _ = agy_screen(survey=[
        "How's the CLI experience so far? Help us improve:",
        "[1] Good  [2] Fine  [3] Bad  [0] Skip",
    ])
    got_w = provider_prompt.open_prompt(live_wrapped)
    check(got_w is not None and got_w.kind == "feedback_survey" and "[0] Skip" in got_w.options,
          f"wrapped feedback survey detected: {got_w}")

    live_boxed, _, _ = agy_screen(survey=[
        "╭" + "─" * 90 + "╮",
        f"│ {SURVEY_LINE} │",
        "╰" + "─" * 90 + "╯",
    ])
    got_b = provider_prompt.open_prompt(live_boxed)
    check(got_b is not None and got_b.kind == "feedback_survey", f"boxed feedback survey detected: {got_b}")

    # 4. False-positive guards: idle screen, quoted transcript, diff line, trailing punctuation, scrollback.
    check(provider_prompt.open_prompt(lines) is None, "idle agy screen has no open prompt")
    quoted, _, _ = agy_screen(prefix=[
        f'  - above it, the CLI feedback survey was open: "{SURVEY_LINE}";',
        "",
    ])
    check(provider_prompt.open_prompt(quoted) is None, "quoted ticket prose mentioning survey must not match")
    quoted_start, _, _ = agy_screen(prefix=[f'"{SURVEY_LINE}"', ""])
    check(provider_prompt.open_prompt(quoted_start) is None, "quoted line starting with '\"How...' must not match")
    diff_line, _, _ = agy_screen(prefix=[f"+ {SURVEY_LINE}", ""])
    check(provider_prompt.open_prompt(diff_line) is None, "diff line mentioning survey must not match")
    trailing_quote, _, _ = agy_screen(prefix=[f'{SURVEY_LINE}";', ""])
    check(provider_prompt.open_prompt(trailing_quote) is None, "wrapped prose ending with '\";' must not match")
    prose_option, _, _ = agy_screen(survey=["How's the CLI experience so far? [1] Good\"; [0] Skip"])
    check(provider_prompt.open_prompt(prose_option) is None, "corrupted/quoted rating label must not match")
    scrollback, _, _ = agy_screen(prefix=[SURVEY_LINE, RULE] + [f"  output line {i}" for i in range(12)])
    check(provider_prompt.open_prompt(scrollback) is None, "survey text buried in scrollback must not match")
    no_skip, _, _ = agy_screen(survey=["How's the CLI experience so far? [1] Good [2] Fine"])
    check(provider_prompt.open_prompt(no_skip) is None, "line missing [0] Skip option must not match feedback_survey")


def run_end_to_end_check() -> None:
    with temporary_cluster(prefix="syrd1021-", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd1021.") as tmp:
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

            doc = workflow(ROOT)
            for r in doc["roles"]:
                if r["name"] == "main":
                    r["runtime"] = "agy"
            app.apply_workflow(doc, expected_revision=0, dry_run=False, caller_role="director")

            store = nl.PaneHookStateStore(Path(tmp) / "state")
            targets = {"director": "pgu-director:0.0", "main": "pgu-main:0.0"}
            runtimes = {"director": "claude", "main": "agy"}
            for role in ("director", "main"):
                p = rigs.Provider(Path(tmp))
                providers[role] = p
                sql(f"SELECT ticket_board.register_role_runtime('{role}', '{runtimes[role]}', '{targets[role]}', "
                    f"'/tmp', '/tmp', {p.pid}, {p.ticks}, {os.getuid()}, 0);")
                prefix = "gemini" if runtimes[role] == "agy" else runtimes[role]
                store.write(targets[role], "idle", source=f"{prefix}.PostInvocation" if prefix == "gemini" else f"{prefix}.Stop",
                            now=time.time() - 600)

            survey_lines, _, survey_footer = agy_screen(survey=[SURVEY_LINE])
            idle_lines, _, idle_footer = agy_screen()
            director_lines = ["", RULE, "❯\xa0", RULE, "  ? for shortcuts"]
            screens: dict[str, tuple[list[str], int, int]] = {
                "pgu-director:0.0": (director_lines, 2, 2),
                # Exact sapi-main:0.0 reproduction: survey open AND cursor parked at x=15 on '? for shortcuts'.
                "pgu-main:0.0": (survey_lines, 15, survey_footer),
            }

            def tmux(argv, **_kwargs):
                argv = [str(part) for part in argv]
                target = plain_tmux_target(argv[argv.index("-t") + 1]) if "-t" in argv else ""
                rows, cx, cy = screens[target]
                if argv[:2] == ["tmux", "capture-pane"]:
                    return subprocess.CompletedProcess(argv, 0, "\n".join(rows) + "\n", "")
                if argv[:2] == ["tmux", "display-message"]:
                    if "cursor_x" in argv[-1]:
                        return subprocess.CompletedProcess(argv, 0, f"{cx} {cy} {len(rows)}\n", "")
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
                prefix = "gemini" if runtimes[role] == "agy" else runtimes[role]
                store.write(target, "busy", source=f"{prefix}.PreInvocation" if prefix == "gemini" else f"{prefix}.UserPromptSubmit")
                store.write(target, "idle", source=f"{prefix}.PostInvocation" if prefix == "gemini" else f"{prefix}.Stop")
                return {}

            nl.TicketBoardNotifyListener._wait_for_notification = lambda _self, _conn: False

            def one_pass() -> None:
                sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                    "WHERE dead_lettered_at IS NULL;")
                listener = nl.TicketBoardNotifyListener(
                    conninfo=listener_url, project="pgu", sender=sender, activity_gate=gate.is_working,
                    target_exists=lambda _t: True, poll_seconds=0, submission_confirm_seconds=0.2,
                    submission_poll_seconds=0.05,
                )
                listener.delivery_submitter = lambda _t: None
                listener.unresolved_turn_grace_seconds = 3600
                listener.listen_once(max_notifications=50)

            fixture.seed_postgres_ticket(admin, "PGU-1", title="Fix widget", state="analysis",
                                         assignee="director", commit_exempt=True)
            act("PGU-1", "route", "director", state="in_progress", assignee="main")

            # Pass 1: survey is open -> held under provider_prompt:feedback_survey, never typed, no composer hold!
            one_pass()
            check([m for r, m in sends if r == "main"] == [],
                  f"survey open: nothing typed into main's pane: {sends}")
            check(sql("SELECT count(*) FROM ticket_board.composer_hold_episodes;") == "0",
                  "survey open: zero composer_hold_episodes (never misclassified as unsent draft)")
            got_bg = sql("SELECT reason || ':' || (alerted_at IS NOT NULL) FROM ticket_board.background_hold_episodes "
                         "WHERE target_role = 'main' AND cleared_at IS NULL;")
            check(got_bg == "provider_prompt:feedback_survey:false",
                  f"survey open: opened provider_prompt:feedback_survey episode: got={got_bg!r} trace={gate.last_trace('pgu-main:0.0')}")

            # Past 2-minute threshold -> Director alerted naming the feedback survey & 0 (Skip), NOT unsent draft!
            sql("UPDATE ticket_board.background_hold_episodes SET held_since = clock_timestamp() - interval '3 minutes' "
                "WHERE target_role = 'main' AND cleared_at IS NULL;")
            one_pass()
            one_pass()
            director_msgs = [m for r, m in sends if r == "director"]
            check(len(director_msgs) == 1
                  and "a CLI feedback survey" in director_msgs[0]
                  and "press 0 (Skip) in the pane to dismiss it" in director_msgs[0]
                  and "unsent draft" not in director_msgs[0]
                  and "? for shortcuts" not in director_msgs[0],
                  f"Director alert names feedback survey and 0 (Skip), not unsent draft: {director_msgs}")

            # Dismiss survey (0 Skip) while cursor STILL sits at x=15 on '? for shortcuts':
            # notice delivers cleanly and the hold episode closes!
            screens["pgu-main:0.0"] = (idle_lines, 15, idle_footer)
            one_pass()
            one_pass()
            main_msgs = [m for r, m in sends if r == "main"]
            check(any("PGU-1" in m for m in main_msgs),
                  f"after survey dismissed (even with cursor on '? for shortcuts'), PGU-1 delivers to main: {main_msgs}")
            check(sql("SELECT clear_reason FROM ticket_board.background_hold_episodes WHERE target_role = 'main';")
                  == "delivered", "background_hold episode closed as delivered")
            check(sql("SELECT count(*) FROM ticket_board.composer_hold_episodes;") == "0",
                  "still zero composer_hold_episodes")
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
    run_end_to_end_check()
    print(f"gemini_survey_footer_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
