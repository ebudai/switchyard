#!/usr/bin/env python3
"""SYRD-1023, in a real browser: Send to Director always records the User's message and delivers it to the Director.

On boards whose declared workflow leaves User Review via `user_reopen` with
`require_reason: false` (every board composed by `compose_legacy_workflow`,
such as rlg and sapi):
* `ui_delegation.describe()` omitted the `text` field on the Send to Director
  operation, and `frontend_script_uat.py` silently dropped what the User typed
  in `[data-uat-message]` when `send.fields` had no non-fixed field.
* Even when a Send to Director comment was recorded (`user_send_to_director` or
  legacy `user_reopen`), `notify_ticket_state_transition()` did not include the
  User's message in the Director's transition notice.

Main runs first from a git archive to prove both symptoms reproduce there. Then
this tree is verified across:
1. Declared board with `user_reopen` (`require_reason: false`, rlg/sapi shape):
   - typed message shown in confirmation, saved as User comment, delivered in
     Director's transition notice, and box cleared;
   - empty box prompts for `Your message (required)` and refuses empty submit;
   - write refusal rolls back atomically, shows `Send to Director refused: ...`
     across redraws, keeps the typed text, and succeeds once cleared;
   - >4,000-char message kept whole in comment, capped at 4,000 chars in notice;
   - Director-initiated `route` out of `user_review` does not re-send an earlier
     User comment;
   - defense-in-depth UI check: a `send` op with only fixed fields still carries
     the typed message.
2. Declared board with `user_send_to_director` (`user_feedback`, `require_reason: true`):
   - message saved as User comment and delivered in Director's transition notice.
3. Legacy board (no declared workflow):
   - message saved as User comment and delivered in Director's transition notice.
"""

from __future__ import annotations

import copy
import io
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.browser_launch import launch  # noqa: E402 - Playwright's build, or the installed headless shell

#: Main's commit this ticket is cut from: the before-run's tree.
BEFORE = "0133d20bd1b0dfa8a06c2806505c38350ddfa35e"
CHECKS = 0
A = "a" * 40
MSG = "The retry loop still stalls after a restart; please look at the logs."
DIALOG_MSG = "Typed in the Send to Director dialog prompt."
REFUSED_MSG = "Send failed; REFUSE-THIS-SEND until storage recovers."
LONG_MSG = "Long UAT report. " + "detail " * 620  # > 4,000 characters
EARLIER_Q = "Question for the Director: should this stay in Triage?"
DEFENSE_MSG = "Carried even if send.fields had only fixed fields."


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, f"FAILED CHECK: {detail}"
    CHECKS += 1


def reopen_workflow(root: Path, base_workflow: dict) -> dict:
    """Declared workflow shaped like rlg/sapi: user_review -> analysis via user_reopen (require_reason: false)."""
    doc = copy.deepcopy(base_workflow)
    doc["stages"] = [s for s in doc["stages"] if s["name"] != "user_feedback"]
    doc["transitions"] = [
        tr for tr in doc["transitions"]
        if tr["from"] != "user_feedback" and tr["to"] != "user_feedback"
    ]
    doc["transitions"].extend([
        {
            "from": "user_review",
            "to": "analysis",
            "action": "user_reopen",
            "label": "Reopen",
            "actors": ["user"],
            "primitive": "reopen",
            "owner_scoped": False,
            "require_commit": False,
            "require_reason": False,
            "clear_signoffs": [],
            "allow_no_code": False,
        },
        {
            "from": "user_review",
            "to": "analysis",
            "action": "route",
            "label": "Route",
            "actors": ["director"],
            "primitive": "move",
            "owner_scoped": False,
            "require_commit": False,
            "require_reason": False,
            "clear_signoffs": [],
            "allow_no_code": False,
        },
    ])
    return doc


def board_case(root: Path, mode: str, *, fixed: bool = True) -> None:
    """Run one board shape: 'reopen_declared', 'feedback_declared', or 'legacy'."""
    for extra in (str(root / "tests"), str(root)):
        if extra not in sys.path:
            sys.path.insert(0, extra)
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    import ticket_board_write_api_test as fixture
    from assigned_implementation_queue_test import build_board, workflow
    from board_ui_user_record import trust_board_ui_users
    from playwright.sync_api import sync_playwright
    from temporary_cluster import temporary_cluster

    from scripts.ticket_board import uat_instructions, ui_delegation

    ui_delegation.TRUST_HEADER_ROLES = False  # production: HTTP is the User's
    phase = mode + ("" if fixed else ", main")
    declared = mode != "legacy"

    with temporary_cluster(prefix="b1023", shutdown="immediate") as cluster:
        admin = build_board(fixture, cluster, root, "board")
        app = fixture.TicketBoardApp(
            cluster.root / "frames",
            cluster.root / "assets",
            project="pgu",
            ticket_prefix="PGU",
            database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE),
        )
        if mode == "reopen_declared":
            app.apply_workflow(reopen_workflow(root, workflow(root)), expected_revision=0, dry_run=False, caller_role="director")
        elif mode == "feedback_declared":
            app.apply_workflow(workflow(root), expected_revision=0, dry_run=False, caller_role="director")

        def sql(statement: str) -> str:
            return fixture.psql(admin, statement).strip()

        def enter_review(ticket: str) -> None:
            fixture.seed_postgres_ticket(
                admin, ticket, title=f"Review item {ticket}", state="dat",
                assignee="director", needs_audit=True, audit_signoff=True,
                needs_user_signoff=True, commit_hash=A,
            )
            uat_instructions.perform(
                app, "set_uat_instructions",
                {"do_this": "Run the check.", "you_should_see": "Healthy output."},
                caller_role="director", ticket_id=ticket,
            )
            if declared:
                app.perform_workflow_action(ticket, "director_dat_sign_off", {}, caller_role="director")
            else:
                app.update_ticket(ticket, {"state": "user_review"}, caller_role="director")
            check(sql(f"SELECT state FROM ticket_board.tickets WHERE id='{ticket}';") == "user_review",
                  f"{phase}: {ticket} entered user_review")

        def user_comments(ticket: str) -> list[str]:
            listed = sql(
                f"SELECT string_agg(text, E'\\x1f' ORDER BY position) FROM ticket_board.ticket_comments "
                f"WHERE ticket_id='{ticket}' AND who='user';"
            )
            return listed.split("\x1f") if listed else []

        def director_notices(ticket: str) -> list[str]:
            listed = sql(
                f"SELECT string_agg(message, E'\\x1f' ORDER BY id) FROM ticket_board.ticket_notification_queue "
                f"WHERE ticket_id='{ticket}' AND target_role='director' AND kind='transition';"
            )
            return listed.split("\x1f") if listed else []

        tickets = (
            ["PGU-1"] if not fixed
            else (["PGU-1", "PGU-2", "PGU-3", "PGU-4", "PGU-5", "PGU-6"] if mode == "reopen_declared" else ["PGU-1"])
        )
        for tid in tickets:
            enter_review(tid)
        notices_before = {tid: len(director_notices(tid)) for tid in tickets}

        trust_board_ui_users(cluster.root / "registry", [{"account": "board-ui-user", "uid": 4242424}], peer_uid=4242424)
        server = fixture.TicketBoardServer(
            ("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier(), write_token="secret-1023",
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with sync_playwright() as playwright:
                browser = launch(playwright)
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                errors: list[str] = []
                page.on("pageerror", lambda err: errors.append(str(err)))
                page.goto(base + "/", wait_until="domcontentloaded")
                page.locator(".card-id", has_text="PGU-1").first.wait_for(timeout=10000)

                def wait_for(predicate, seconds: float = 10.0) -> bool:
                    deadline = time.monotonic() + seconds
                    while time.monotonic() < deadline:
                        if predicate():
                            return True
                        page.wait_for_timeout(100)
                    return predicate()

                def open_ticket(tid: str) -> str:
                    if page.locator("#detailOverlay:not([hidden])").count():
                        page.keyboard.press("Escape")
                        page.locator("#detailOverlay").wait_for(state="hidden", timeout=5000)
                    page.locator(".card", has=page.locator(".card-id", has_text=tid)).first.click()
                    panel = f"[data-uat-panel='{tid}']"
                    page.locator(f"{panel} [data-uat-decision='send']").wait_for(timeout=10000)
                    return panel

                # 1. Main symptom or fixed typed Send to Director
                if fixed and mode == "reopen_declared":
                    described_send = page.evaluate(
                        """async () => {
                          const res = await describeBoardUiActions('PGU-1');
                          return (res.operations || []).find((op) => op.uat_decision === 'send') || null;
                        }"""
                    )
                    send_fields = [f for f in (described_send or {}).get("fields", []) if f.get("kind") != "fixed"]
                    check(
                        described_send is not None and described_send.get("operation") == "user_reopen"
                        and len(send_fields) == 1 and send_fields[0].get("name") == "text"
                        and send_fields[0].get("required") is True,
                        f"{phase}: describe() includes required text field on user_reopen: {described_send}",
                    )
                panel = open_ticket("PGU-1")
                page.locator(f"{panel} [data-uat-message]").fill(MSG)
                page.locator(f"{panel} [data-uat-decision='send']").click()
                dialog = page.locator(".board-ui-dialog")
                dialog.wait_for(timeout=5000)
                check(dialog.locator("[data-board-ui-summary]").count() == 1,
                      f"{phase}: typed message opens confirmation summary directly")
                summary = dialog.locator("[data-board-ui-summary]").inner_text()
                want_state = "user_feedback" if mode == "feedback_declared" else "analysis"

                if not fixed:
                    dialog.locator("[data-board-ui-confirm]").click()
                    check(wait_for(lambda: sql("SELECT state FROM ticket_board.tickets WHERE id='PGU-1';") == want_state),
                          f"{phase}: ticket moved to {want_state}")
                    new_notices = director_notices("PGU-1")[notices_before["PGU-1"]:]
                    if mode == "reopen_declared":
                        check(MSG not in summary and user_comments("PGU-1") == [],
                              f"{phase}: main drops typed message on user_reopen: summary={summary!r} comments={user_comments('PGU-1')}")
                    check(new_notices and not any(MSG in n for n in new_notices),
                          f"{phase}: main's Director notice does not carry the User's message: {new_notices}")
                    browser.close()
                    return

                check(MSG in summary, f"{phase}: confirmation dialog shows the User's message: {summary!r}")
                dialog.locator("[data-board-ui-confirm]").click()
                check(wait_for(lambda: sql("SELECT state FROM ticket_board.tickets WHERE id='PGU-1';") == want_state),
                      f"{phase}: PGU-1 moved to {want_state}")
                check(user_comments("PGU-1") == [MSG], f"{phase}: User comment recorded once: {user_comments('PGU-1')}")
                check(wait_for(lambda: len(director_notices("PGU-1")) > notices_before["PGU-1"]),
                      f"{phase}: Director transition notice enqueued")
                sent_notice = director_notices("PGU-1")[-1]
                check(f": the User sent a message: {MSG}" in sent_notice and "accepted it" not in sent_notice,
                      f"{phase}: Director notice carries the User's message: {sent_notice!r}")

                if mode != "reopen_declared":
                    check(errors == [], f"{phase}: no page errors: {errors}")
                    browser.close()
                    return

                # 2. Empty UAT box -> dialog prompts for required message and refuses blank submit
                panel = open_ticket("PGU-2")
                check(page.locator(f"{panel} [data-uat-message]").input_value() == "", f"{phase}: box starts empty")
                page.locator(f"{panel} [data-uat-decision='send']").click()
                dialog = page.locator(".board-ui-dialog")
                dialog.wait_for(timeout=5000)
                check(dialog.locator("[data-board-ui-field='text']").count() == 1,
                      f"{phase}: empty box prompts for message in dialog")
                dialog.locator("[data-board-ui-review]").click()
                check("required" in dialog.locator("[data-board-ui-error]").inner_text().lower(),
                      f"{phase}: blank message refused: {dialog.locator('[data-board-ui-error]').inner_text()!r}")
                check(sql("SELECT state FROM ticket_board.tickets WHERE id='PGU-2';") == "user_review",
                      f"{phase}: PGU-2 stays in user_review when message is blank")
                dialog.locator("[data-board-ui-field='text']").fill(DIALOG_MSG)
                dialog.locator("[data-board-ui-review]").click()
                dialog.locator("[data-board-ui-confirm]").wait_for(timeout=5000)
                check(DIALOG_MSG in dialog.locator("[data-board-ui-summary]").inner_text(),
                      f"{phase}: dialog summary carries prompted message")
                dialog.locator("[data-board-ui-confirm]").click()
                check(wait_for(lambda: sql("SELECT state FROM ticket_board.tickets WHERE id='PGU-2';") == "analysis"),
                      f"{phase}: PGU-2 moved to analysis after entering message")
                check(user_comments("PGU-2") == [DIALOG_MSG], f"{phase}: prompted message saved: {user_comments('PGU-2')}")
                pgu2_notices = director_notices("PGU-2")[notices_before["PGU-2"]:]
                check(bool(pgu2_notices) and f": the User sent a message: {DIALOG_MSG}" in pgu2_notices[-1],
                      f"{phase}: Director notice carries prompted message: {pgu2_notices!r}")

                # 3. Failing write rolls back atomically, says why in the panel across redraws, keeps the text
                sql(
                    "CREATE FUNCTION ticket_board.refuse_1023_send() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                    "IF NEW.text LIKE '%REFUSE-THIS-SEND%' THEN RAISE EXCEPTION 'the comment store is unavailable'; END IF; "
                    "RETURN NEW; END; $$; "
                    "CREATE TRIGGER refuse_send BEFORE INSERT ON ticket_board.ticket_comments "
                    "FOR EACH ROW EXECUTE FUNCTION ticket_board.refuse_1023_send();"
                )
                panel = open_ticket("PGU-3")
                page.locator(f"{panel} [data-uat-message]").fill(REFUSED_MSG)
                page.locator(f"{panel} [data-uat-decision='send']").click()
                page.locator(".board-ui-dialog [data-board-ui-confirm]").click()
                refusal = f"{panel} [data-uat-refusal]"
                check(wait_for(lambda: page.locator(refusal).is_visible()
                               and "the comment store is unavailable" in page.locator(refusal).inner_text()),
                      f"{phase}: refusal shown in panel: {page.locator(refusal).all_inner_texts()}")
                check(page.locator(refusal).inner_text() == "Send to Director refused: the comment store is unavailable",
                      f"{phase}: exact refusal wording: {page.locator(refusal).inner_text()!r}")
                check(sql("SELECT state FROM ticket_board.tickets WHERE id='PGU-3';") == "user_review",
                      f"{phase}: ticket stays in user_review on write failure")
                check(user_comments("PGU-3") == [], f"{phase}: no comment saved on failure")
                check(len(director_notices("PGU-3")) == notices_before["PGU-3"],
                      f"{phase}: no Director notice enqueued on failure")
                check(page.locator(f"{panel} [data-uat-message]").input_value() == REFUSED_MSG,
                      f"{phase}: typed message preserved in box on failure")
                # Redraw preserves the refusal.
                box = f"{panel} [data-uat-message]"
                page.locator(box).evaluate("el => { el.dataset.drawn = 'before'; }")
                sql("SELECT ticket_board.append_ticket_comment('PGU-1', 'director', $c$Trigger redraw.$c$);")
                check(wait_for(lambda: page.locator(box).count() == 1 and page.locator(box).get_attribute("data-drawn") is None),
                      f"{phase}: panel redrawn on board update")
                check(page.locator(refusal).is_visible()
                      and page.locator(refusal).inner_text() == "Send to Director refused: the comment store is unavailable",
                      f"{phase}: refusal kept across redraw: {page.locator(refusal).all_inner_texts()}")
                sql("DROP TRIGGER refuse_send ON ticket_board.ticket_comments;")
                # Retry succeeds once storage recovers.
                page.locator(f"{panel} [data-uat-decision='send']").click()
                page.locator(".board-ui-dialog [data-board-ui-confirm]").click()
                check(wait_for(lambda: sql("SELECT state FROM ticket_board.tickets WHERE id='PGU-3';") == "analysis"),
                      f"{phase}: retry succeeds once comment store recovers")
                check(user_comments("PGU-3") == [REFUSED_MSG], f"{phase}: retried message recorded")
                pgu3_notices = director_notices("PGU-3")[notices_before["PGU-3"]:]
                check(bool(pgu3_notices) and f": the User sent a message: {REFUSED_MSG}" in pgu3_notices[-1],
                      f"{phase}: Director notice carries retried message: {pgu3_notices!r}")

                # 4. Long message (>4,000 chars): comment keeps all of it, notice caps at 4,000 chars
                panel = open_ticket("PGU-4")
                page.locator(f"{panel} [data-uat-message]").fill(LONG_MSG)
                page.locator(f"{panel} [data-uat-decision='send']").click()
                page.locator(".board-ui-dialog [data-board-ui-confirm]").click()
                check(wait_for(lambda: sql("SELECT state FROM ticket_board.tickets WHERE id='PGU-4';") == "analysis"),
                      f"{phase}: long message sent")
                check(user_comments("PGU-4") == [LONG_MSG.strip()], f"{phase}: comment keeps full long message")
                pgu4_notices = director_notices("PGU-4")[notices_before["PGU-4"]:]
                check(bool(pgu4_notices), f"{phase}: long Director notice enqueued")
                long_notice = pgu4_notices[-1]
                expected_cap = (
                    f": the User sent a message: {LONG_MSG.strip()[:4000]} ... "
                    "(the whole message is the User's comment on the ticket)"
                )
                check(expected_cap in long_notice and LONG_MSG.strip() not in long_notice,
                      f"{phase}: long notice capped at 4,000 chars: {long_notice[:100]!r} ... {long_notice[-100:]!r}")

                # 5. Earlier User comment from a previous transaction is NOT re-sent on an empty user_reopen
                sql(f"SELECT ticket_board.append_ticket_comment('PGU-5', 'user', $c${EARLIER_Q}$c$);")
                app.perform_workflow_action("PGU-5", "user_reopen", {"target": "analysis"}, caller_role="user")
                check(sql("SELECT state FROM ticket_board.tickets WHERE id='PGU-5';") == "analysis",
                      f"{phase}: empty user_reopen moved PGU-5 to analysis")
                pgu5_notices = director_notices("PGU-5")[notices_before["PGU-5"]:]
                check(bool(pgu5_notices), f"{phase}: Director notice enqueued for PGU-5: {pgu5_notices}")
                check("the User sent a message" not in pgu5_notices[-1] and EARLIER_Q not in pgu5_notices[-1],
                      f"{phase}: earlier User comment is not re-sent in notice: {pgu5_notices[-1]!r}")

                # 6. Defense-in-depth in frontend_script_uat.py: even if describe omits non-fixed fields, UI still sends text
                page.evaluate(
                    """() => {
                      const orig = window.describeBoardUiActions;
                      window.describeBoardUiActions = async (id) => {
                        const res = await orig(id);
                        return {
                          ...res,
                          operations: (res.operations || []).map((op) => op.uat_decision === 'send'
                            ? { ...op, fields: (op.fields || []).filter((f) => f.kind === 'fixed') } : op),
                        };
                      };
                    }"""
                )
                panel = open_ticket("PGU-6")
                # Empty box under stripped fields still prompts and refuses blank submit
                page.locator(f"{panel} [data-uat-decision='send']").click()
                dialog = page.locator(".board-ui-dialog")
                dialog.wait_for(timeout=5000)
                check(dialog.locator("[data-board-ui-review]").count() == 1,
                      f"{phase}: frontend defense-in-depth opens message form when box is empty")
                dialog.locator("[data-board-ui-review]").click()
                check("required" in dialog.locator("[data-board-ui-error]").inner_text().lower(),
                      f"{phase}: frontend defense-in-depth refuses blank message")
                dialog.locator("[data-board-ui-cancel]").click()
                page.locator(f"{panel} [data-uat-message]").fill(DEFENSE_MSG)
                page.locator(f"{panel} [data-uat-decision='send']").click()
                dialog = page.locator(".board-ui-dialog")
                dialog.wait_for(timeout=5000)
                check(DEFENSE_MSG in dialog.locator("[data-board-ui-summary]").inner_text(),
                      f"{phase}: frontend defense-in-depth includes typed message even with fixed-only fields")
                dialog.locator("[data-board-ui-confirm]").click()
                check(wait_for(lambda: sql("SELECT state FROM ticket_board.tickets WHERE id='PGU-6';") == "analysis"),
                      f"{phase}: PGU-6 moved to analysis via frontend fallback")
                check(user_comments("PGU-6") == [DEFENSE_MSG],
                      f"{phase}: frontend defense-in-depth saved User comment: {user_comments('PGU-6')}")
                pgu6_notices = director_notices("PGU-6")[notices_before["PGU-6"]:]
                check(bool(pgu6_notices) and f": the User sent a message: {DEFENSE_MSG}" in pgu6_notices[-1],
                      f"{phase}: Director notice carries defense-in-depth message: {pgu6_notices!r}")

                check(errors == [], f"{phase}: no page errors: {errors}")
                browser.close()
        finally:
            server.shutdown()
            server.server_close()


def schema_mirrors_the_migration(root: Path) -> None:
    def body(path: Path) -> str:
        text = path.read_text()
        starts = [m.start() for m in re.finditer(r"CREATE OR REPLACE FUNCTION ticket_board\.notify_ticket_state_transition\(\)", text)]
        return text[starts[-1]:text.index("\n$$;", starts[-1]) + 4] if starts else ""

    migrations = sorted(
        (root / "scripts/ticket_board/migrations").glob("pgu*.sql"),
        key=lambda path: int(re.match(r"pgu(\d+)", path.name).group(1)),
    )
    defining = [path for path in migrations if body(path)]
    check(defining[-1].name == "pgu1080_syrd1023_send_to_director_message_in_notice.sql",
          f"newest notify_ticket_state_transition migration is pgu1080: {defining[-1].name}")
    check(body(defining[-1]) == body(root / "scripts/ticket_board/schema.sql"),
          "schema.sql mirrors pgu1080 notify_ticket_state_transition byte for byte")


def main_first() -> None:
    with tempfile.TemporaryDirectory(prefix="t1023-") as scratch:
        tree = Path(scratch) / "main"
        tree.mkdir()
        archive = subprocess.run(["git", "-C", str(ROOT), "archive", BEFORE], check=True, capture_output=True).stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
            bundle.extractall(tree, filter="data")
        for mode in ("reopen_declared", "feedback_declared"):
            result = subprocess.run(
                [sys.executable, "-I", str(Path(__file__).resolve()), "--main", str(tree), mode],
                capture_output=True, text=True, env=os.environ.copy(),
            )
            check(result.returncode == 0, f"main {mode} ran: {result.stdout[-2000:]} {result.stderr[-3000:]}")
            check(f"main {mode}: reproduced" in result.stdout,
                  f"main {mode} reproduced bug: {result.stdout[-500:]}")


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[0] == "--main":
        board_case(Path(argv[1]), argv[2], fixed=False)
        print(f"main {argv[2]}: reproduced ({CHECKS} checks)")
        return 0
    if os.environ.get("SYRD1023_MUTATION_SKIP_BEFORE") != "1":
        main_first()
    if os.environ.get("SYRD1023_MUTATION_SKIP_PARITY") != "1":
        schema_mirrors_the_migration(ROOT)
    board_case(ROOT, "reopen_declared", fixed=True)
    board_case(ROOT, "feedback_declared", fixed=True)
    board_case(ROOT, "legacy", fixed=True)
    print(f"uat_send_to_director_message_browser_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
