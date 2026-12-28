#!/usr/bin/env python3
"""SYRD-1029, in a real browser: safe Markdown renders in the UAT panel and ticket comments, with zero raw HTML.

A production-built board with the shipped workflow and the real server, served as production serves it
(HTTP acts as the User only), with Chromium driving the real page on desktop (1280x800) and phone
(390x844, touch). Main runs first from a git archive, then this tree:

- On main: the UAT panel and comments show `**Q1, how often mimics appear:** **about 15% of chests…**`
  and nested `- ` lists as literal asterisks and dashes (no `<strong>`, `<em>`, `<ul>`, `<ol>`).
- Here, on both desktop and phone:
  * UAT panel (Do this / You should see / Then choose, plus User question & Director reply) renders
    bold, italic, nested unordered/ordered lists, indented fenced code blocks inside lists, inline code,
    and safe `http:`/`https:` links, while keeping `snake_case`, `2 * 3 * 4`, code contents, unsafe
    links (`javascript:`, `data:`, `vbscript:`, relative, scheme-relative, spaced, unclosed), and raw
    HTML (`<script>`, `<img onerror>`, `<svg onload>`, `<b>`) strictly literal text;
  * Ticket comments render the same safe Markdown subset AND keep ticket references (`PGU-2`,
    `other:PGU-1`) clickable outside code and links, without turning refs inside code/links into buttons;
  * Stored UAT instructions remain unchanged byte-for-byte; nothing overflows the panel width;
    zero XSS executions, zero dialogs, zero page errors.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import fixture_processes  # SYRD-1252: a child that runs this suite dies with it
import signal
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.browser_launch import launch  # noqa: E402

#: Main's commit this ticket is cut from: the before-run's tree.
BEFORE = "066de1b3e9408f22254b4a682e314f03038735d7"
PANE_ENV_PREFIXES = ("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL")
A = "a" * 40
GUIDE_URL = "https://example.com/docs/Mimic_(chest)"
NOTE_URL = "https://example.com/notes#feel"
REPLY_URL = "https://example.com/reply"
COMMENT_URL = "https://example.com/tickets/PGU-2"

INERT_LINKS = [
    "[js](javascript:alert(document.domain))",
    "[data](data:text/html,<b>x</b>)",
    "[vb](vbscript:msgbox(1))",
    "[rel](/api/tickets)",
    "[proto](//evil.example/x)",
    "[spaced](https://example.com/a b)",
    "[unclosed](https://example.com/half",
]
RAW_HTML = [
    "<script>window.__syrd1029_xss=1</script>",
    '<img src=x onerror="window.__syrd1029_xss=2">',
    '<svg onload="window.__syrd1029_xss=3">',
    "<b>raw-b</b>",
]

DO_THIS = "\n".join([
    "- **Q1, how often mimics appear:** **about 15% of chests\u2026**",
    "  - Rare (~5%), *subtle* with `mimic_spawn_rate`",
    "  - Default (~15%), _balanced_ for 2 * 3 * 4 rooms",
    "    - ***Very high*** (~30%) for challenge runs",
    "- **Q2, mimic telegraph:**",
    "  1. Run the preview:",
    "     ```bash",
    "     switchyard status --flag **not-bold** <b>raw</b>",
    "     ```",
    f"  2. Read the [**mimic guide**]({GUIDE_URL}) and check `**inline_code** [not](https://example.com/code)`.",
    "",
    f"Ignore {' '.join(INERT_LINKS)} and raw HTML {' '.join(RAW_HTML)}.",
])

YOU_SHOULD_SEE = "\n".join([
    f"The chest table matches [feel notes]({NOTE_URL}) with **bold defaults** and *italic notes*.",
    "1. First check passes.",
    "",
    "2. Second check passes.",
])

THEN_CHOOSE = "**Accept** if the defaults feel right, or *Send to Director* with your preferred `mimic_spawn_rate`."

COMMENT_MD = "\n".join([
    "Check **PGU-2** and *emphasis* plus other:PGU-1 (not `PGU-2` or [PGU-2](" + COMMENT_URL + ")).",
    "- **Outer bullet**",
    "  - Nested bullet with `mimic_spawn_rate`",
    "```",
    "PGU-2 **literal** <script>window.__syrd1029_xss=4</script>",
    "```",
    f"Unsafe [bad](javascript:alert(9)) and {RAW_HTML[1]} {RAW_HTML[3]}.",
])

CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, f"FAILED CHECK: {detail}"
    CHECKS += 1


def scenario(root: Path, prefix: str) -> dict:
    for extra in (str(root), str(root / "tests")):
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

    ui_delegation.TRUST_HEADER_ROLES = False
    out: dict = {}
    with temporary_cluster(prefix=prefix, shutdown="immediate") as cluster:
        admin = build_board(fixture, cluster, root, "board")
        app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets",
            project="pgu", ticket_prefix="PGU",
            database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE),
        )
        app.apply_workflow(workflow(root), expected_revision=0, dry_run=False, caller_role="director")

        def sql(statement: str) -> str:
            return fixture.psql(admin, statement).strip()

        for ticket in ("PGU-1", "PGU-2"):
            fixture.seed_postgres_ticket(
                admin, ticket, title=f"Mimic feel check {ticket}", state="dat", assignee="director",
                needs_audit=True, audit_signoff=True, needs_user_signoff=True, commit_hash=A,
            )
            uat_instructions.perform(
                app, "set_uat_instructions",
                {"do_this": DO_THIS, "you_should_see": YOU_SHOULD_SEE, "then_choose": THEN_CHOOSE},
                caller_role="director", ticket_id=ticket,
            )
            app.perform_workflow_action(ticket, "director_dat_sign_off", {}, caller_role="director")
        sql(f"SELECT ticket_board.append_ticket_comment('PGU-1', 'director', $c${COMMENT_MD}$c$);")
        out["stored"] = sql(
            "SELECT md5(do_this) || ' ' || md5(you_should_see) || ' ' || md5(then_choose) "
            "FROM ticket_board.ticket_uat_instructions WHERE ticket_id = 'PGU-1' AND superseded_at IS NULL;"
        )

        trust_board_ui_users(cluster.root / "registry", [{"account": "board-ui-user", "uid": 4242424}], peer_uid=4242424)
        server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
        threading.Thread(target=server.serve_forever, daemon=True).start()
        board = f"http://127.0.0.1:{server.server_port}/"
        try:
            with sync_playwright() as playwright:
                browser = launch(playwright)
                errors: list[str] = []
                dialogs: list[str] = []
                opened: list[str] = []

                def make_context(**options):
                    ctx = browser.new_context(**options)
                    ctx.route(
                        re.compile(r"^https?://example\.com/"),
                        lambda route: route.fulfill(status=200, content_type="text/plain", body="stand-in"),
                    )
                    ctx.on("page", lambda p: opened.append(p.url))
                    page = ctx.new_page()
                    page.on("pageerror", lambda err: errors.append(str(err)))
                    page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
                    return ctx, page

                def wait_for(page, pred, seconds: float = 10.0) -> bool:
                    end = time.monotonic() + seconds
                    while time.monotonic() < end:
                        if pred():
                            return True
                        page.wait_for_timeout(100)
                    return pred()

                def inspect_panel(page, ticket: str) -> dict:
                    sel = f"[data-uat-panel='{ticket}']"
                    page.locator(sel).wait_for(timeout=15000)
                    wait_for(page, lambda: page.locator(f"{sel} [data-uat-decision], {sel} .soft-note").count() > 0)
                    return page.locator(sel).evaluate("""el => {
                      const part = (name) => el.querySelector(`[data-uat-part='${name}'] .uat-part-text`);
                      const doEl = part('do_this');
                      const seeEl = part('you_should_see');
                      const chooseEl = part('then_choose');
                      const labelColor = getComputedStyle(el.querySelector('.uat-part-label')).color;
                      return {
                        do_text: doEl.textContent,
                        do_strongs: [...doEl.querySelectorAll('strong')].map(n => n.textContent),
                        do_ems: [...doEl.querySelectorAll('em')].map(n => n.textContent),
                        do_uls: doEl.querySelectorAll('ul').length,
                        do_nested_uls: doEl.querySelectorAll('ul ul').length,
                        do_deep_uls: doEl.querySelectorAll('ul ul ul').length,
                        do_ols_in_ul: doEl.querySelectorAll('ul ol').length,
                        do_ol_items: [...doEl.querySelectorAll('ul ol > li')].length,
                        do_code_in_li: doEl.querySelectorAll('li .uat-code-block pre code').length,
                        do_copy_buttons: doEl.querySelectorAll('.uat-copy').length,
                        do_codes: [...doEl.querySelectorAll('code')].map(n => n.textContent),
                        do_anchors: [...doEl.querySelectorAll('a')].map(a => ({
                          text: a.textContent,
                          href: a.getAttribute('href'),
                          target: a.target,
                          rel: a.rel,
                          hasStrong: a.querySelectorAll('strong').length,
                          accent: getComputedStyle(a).color === labelColor,
                        })),
                        see_ols: seeEl.querySelectorAll('ol').length,
                        see_ol_items: [...seeEl.querySelectorAll('ol > li')].map(n => n.textContent),
                        see_strongs: [...seeEl.querySelectorAll('strong')].map(n => n.textContent),
                        see_ems: [...seeEl.querySelectorAll('em')].map(n => n.textContent),
                        choose_strongs: [...chooseEl.querySelectorAll('strong')].map(n => n.textContent),
                        choose_ems: [...chooseEl.querySelectorAll('em')].map(n => n.textContent),
                        choose_codes: [...chooseEl.querySelectorAll('code')].map(n => n.textContent),
                        raw_html_nodes: el.querySelectorAll('script, img, svg, b').length,
                        xss_global: window.__syrd1029_xss ?? null,
                        fits: el.scrollWidth <= el.clientWidth,
                        nested_ul_style: doEl.querySelector('ul ul') ? getComputedStyle(doEl.querySelector('ul ul')).listStyleType : null,
                        deep_ul_style: doEl.querySelector('ul ul ul') ? getComputedStyle(doEl.querySelector('ul ul ul')).listStyleType : null,
                        copy_compact: (() => {
                          const blk = doEl.querySelector('.uat-code-block');
                          const btn = doEl.querySelector('.uat-copy');
                          return !!(blk && btn && btn.getBoundingClientRect().width < blk.getBoundingClientRect().width / 2);
                        })(),
                      };
                    }""")

                def inspect_comment(page) -> dict:
                    page.locator(".comment").first.wait_for(timeout=10000)
                    return page.locator(".comment").first.evaluate("""el => {
                      const body = el.querySelector('.body-text');
                      return {
                        first_strong: el.querySelector('strong')?.textContent || '',
                        body_text: body.textContent,
                        body_strongs: [...body.querySelectorAll('strong')].map(n => n.textContent),
                        body_ems: [...body.querySelectorAll('em')].map(n => n.textContent),
                        body_nested_uls: body.querySelectorAll('ul ul').length,
                        body_codes: [...body.querySelectorAll('code')].map(n => n.textContent),
                        body_copy_buttons: body.querySelectorAll('.uat-copy').length,
                        body_anchors: [...body.querySelectorAll('a')].map(a => ({
                          text: a.textContent,
                          href: a.getAttribute('href'),
                          target: a.target,
                          rel: a.rel,
                        })),
                        ticket_refs: [...body.querySelectorAll('button.ticket-ref')].map(b => ({
                          text: b.textContent,
                          inCode: !!b.closest('code, pre'),
                          inLink: !!b.closest('a'),
                        })),
                        raw_html_nodes: body.querySelectorAll('script, img, svg, b').length,
                        xss_global: window.__syrd1029_xss ?? null,
                      };
                    }""")

                def follow_guide(ctx, page, ticket: str, how: str) -> str | None:
                    link = page.locator(f"[data-uat-panel='{ticket}'] a", has_text="mimic guide")
                    if link.count() != 1:
                        return None
                    with ctx.expect_page(timeout=10000) as popup:
                        getattr(link, how)()
                    popup.value.wait_for_load_state()
                    url = popup.value.url
                    popup.value.close()
                    return url

                def confirm(page) -> None:
                    dialog = page.locator(".board-ui-dialog")
                    dialog.wait_for(timeout=5000)
                    dialog.locator("[data-board-ui-confirm]").click()

                # -- Desktop ------------------------------------------------------------------------
                ctx, page = make_context(viewport={"width": 1280, "height": 800})
                page.goto(board + "#ticket=PGU-1", wait_until="domcontentloaded")
                out["desktop"] = inspect_panel(page, "PGU-1")
                out["desktop_comment"] = inspect_comment(page)
                out["desktop_opens"] = follow_guide(ctx, page, "PGU-1", "click")

                # Click ticket reference button inside comment bold text -> opens PGU-2
                ref_btn = page.locator(".comment .body-text button.ticket-ref", has_text="PGU-2").first
                if ref_btn.count() == 1:
                    ref_btn.click()
                    wait_for(page, lambda: page.locator("[data-uat-panel='PGU-2']").count() == 1)
                    out["comment_ref_opened"] = page.locator("[data-uat-panel='PGU-2']").count() == 1
                else:
                    out["comment_ref_opened"] = False

                # Return to PGU-1 and check question + Director reply markdown
                page.keyboard.press("Escape")
                page.locator(".card", has=page.locator(".card-id", has_text="PGU-1")).first.click()
                inspect_panel(page, "PGU-1")
                page.locator("[data-uat-panel='PGU-1'] [data-uat-message]").fill(
                    "Is **15%** good?\n- Option A\n- Option B"
                )
                page.locator("[data-uat-panel='PGU-1'] .uat-ask").click()
                confirm(page)
                wait_for(page, lambda: page.locator("[data-uat-panel='PGU-1'] [data-uat-thread]").count() == 1)
                sql(
                    "SELECT ticket_board.append_ticket_comment('PGU-1', 'director', "
                    f"$c$Yes, **15%** is the default; see [notes]({REPLY_URL}).$c$);"
                )
                page.reload(wait_until="domcontentloaded")
                inspect_panel(page, "PGU-1")
                thread_sel = "[data-uat-panel='PGU-1'] [data-uat-thread]"
                wait_for(page, lambda: "default; see" in (page.locator(thread_sel).text_content() or ""))
                out["thread"] = page.locator(thread_sel).evaluate("""el => ({
                  strongs: [...el.querySelectorAll('strong')].map(n => n.textContent),
                  lis: [...el.querySelectorAll('li')].map(n => n.textContent),
                  anchors: [...el.querySelectorAll('a')].map(a => a.getAttribute('href')),
                })""")
                ctx.close()

                # -- Phone --------------------------------------------------------------------------
                ctx, page = make_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
                page.goto(board + "#ticket=PGU-2", wait_until="domcontentloaded")
                out["phone"] = inspect_panel(page, "PGU-2")
                out["phone_opens"] = follow_guide(ctx, page, "PGU-2", "tap")
                ctx.close()

                out["dialogs"] = dialogs
                out["errors"] = errors
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
    return out


def tree_at(commit: str, into: Path) -> Path:
    archive = subprocess.run(
        ["git", "-C", str(ROOT), "archive", commit, "scripts", "examples", "tests"],
        check=True, capture_output=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(into, filter="data")
    return into


def run(root: Path, prefix: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(PANE_ENV_PREFIXES)}
    child = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--scenario", str(root), prefix], preexec_fn=fixture_processes.child_dies_with_this_process(signal.SIGTERM),
        capture_output=True, text=True, timeout=900, stdin=subprocess.DEVNULL,
        env={**env, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert child.returncode == 0, child.stdout[-2000:] + child.stderr[-4000:]
    return json.loads(child.stdout.strip().splitlines()[-1])


def verify_stored(got: dict, side: str) -> None:
    want = " ".join(hashlib.md5(text.encode()).hexdigest() for text in (DO_THIS, YOU_SHOULD_SEE, THEN_CHOOSE))
    check(got["stored"] == want, f"{side}: UAT instructions stored verbatim")


def verify_before(got: dict) -> None:
    verify_stored(got, "main")
    for device in ("desktop", "phone"):
        seen = got[device]
        check(
            "**Q1, how often mimics appear:** **about 15% of chests\u2026**" in seen["do_text"]
            and seen["do_strongs"] == []
            and seen["do_uls"] == 0,
            f"main, {device}: bold and lists show as literal text: {seen}",
        )
    cmt = got["desktop_comment"]
    check(
        "**PGU-2**" in cmt["body_text"] and cmt["body_strongs"] == [] and cmt["body_nested_uls"] == 0,
        f"main: comments also show Markdown literally: {cmt}",
    )


def verify_candidate(got: dict) -> None:
    verify_stored(got, "here")
    for device in ("desktop", "phone"):
        seen = got[device]
        check(
            seen["do_strongs"] == [
                "Q1, how often mimics appear:",
                "about 15% of chests\u2026",
                "Very high",
                "Q2, mimic telegraph:",
                "mimic guide",
            ],
            f"{device}: bold spans rendered in Do this: {seen['do_strongs']}",
        )
        check(
            "**Q1" not in seen["do_text"] and "**about" not in seen["do_text"],
            f"{device}: no literal bold asterisks remain in mimic question: {seen['do_text']}",
        )
        check(
            seen["do_ems"] == ["subtle", "balanced", "Very high"],
            f"{device}: italic spans rendered cleanly (snake_case and 2*3*4 stay literal): {seen['do_ems']}",
        )
        check(
            "2 * 3 * 4" in seen["do_text"] and "mimic_spawn_rate" in seen["do_text"],
            f"{device}: math and snake_case text preserved: {seen['do_text']}",
        )
        check(
            seen["do_uls"] == 3 and seen["do_nested_uls"] == 2 and seen["do_deep_uls"] == 1
            and seen["do_ols_in_ul"] == 1 and seen["do_ol_items"] == 2,
            f"{device}: nested unordered and ordered lists rendered: {seen}",
        )
        check(
            seen["do_code_in_li"] == 1 and seen["do_copy_buttons"] == 1,
            f"{device}: indented fenced code block stays inside list item with Copy button: {seen}",
        )
        check(
            seen["do_codes"] == [
                "mimic_spawn_rate",
                "switchyard status --flag **not-bold** <b>raw</b>",
                "**inline_code** [not](https://example.com/code)",
            ],
            f"{device}: inline and fenced code keep Markdown/HTML literal: {seen['do_codes']}",
        )
        check(
            seen["do_anchors"] == [{
                "text": "mimic guide",
                "href": GUIDE_URL,
                "target": "_blank",
                "rel": "noopener noreferrer",
                "hasStrong": 1,
                "accent": True,
            }],
            f"{device}: only safe link is an anchor, formatted and accent-colored: {seen['do_anchors']}",
        )
        check(
            all(inert in seen["do_text"] for inert in INERT_LINKS),
            f"{device}: unsafe/malformed links stay literal text: {seen['do_text']}",
        )
        check(
            all(raw in seen["do_text"] for raw in RAW_HTML),
            f"{device}: raw HTML payloads stay literal text: {seen['do_text']}",
        )
        check(
            seen["raw_html_nodes"] == 0 and seen["xss_global"] is None,
            f"{device}: zero raw HTML DOM nodes and zero XSS execution: {seen}",
        )
        check(
            seen["see_ols"] == 1 and seen["see_ol_items"] == ["First check passes.", "Second check passes."]
            and seen["see_strongs"] == ["bold defaults"] and seen["see_ems"] == ["italic notes"],
            f"{device}: You should see renders Markdown cleanly: {seen}",
        )
        check(
            seen["choose_strongs"] == ["Accept"] and seen["choose_ems"] == ["Send to Director"]
            and seen["choose_codes"] == ["mimic_spawn_rate"],
            f"{device}: Then choose renders Markdown cleanly: {seen}",
        )
        check(seen["fits"], f"{device}: panel does not overflow viewport width")
        check(
            seen["nested_ul_style"] == "circle" and seen["deep_ul_style"] == "square" and seen["copy_compact"],
            f"{device}: markdown list/code CSS applied: {seen}",
        )

    check(got["desktop_opens"] == GUIDE_URL, f"desktop: clicking formatted link opens target: {got['desktop_opens']}")
    check(got["phone_opens"] == GUIDE_URL, f"phone: tapping formatted link opens target: {got['phone_opens']}")
    check(
        got["thread"] == {"strongs": ["15%", "15%"], "lis": ["Option A", "Option B"], "anchors": [REPLY_URL]},
        f"question and Director reply render Markdown too: {got['thread']}",
    )

    cmt = got["desktop_comment"]
    check(cmt["first_strong"] == "director", f"comment author <strong> stays first: {cmt['first_strong']}")
    check(cmt["body_strongs"] == ["PGU-2", "Outer bullet"], f"comment bold rendered: {cmt['body_strongs']}")
    check(cmt["body_ems"] == ["emphasis"], f"comment italic rendered: {cmt['body_ems']}")
    check(cmt["body_nested_uls"] == 1, f"comment nested list rendered: {cmt['body_nested_uls']}")
    check(
        cmt["body_codes"] == [
            "PGU-2",
            "mimic_spawn_rate",
            "PGU-2 **literal** <script>window.__syrd1029_xss=4</script>",
        ] and cmt["body_copy_buttons"] == 1,
        f"comment inline and fenced code rendered: {cmt}",
    )
    check(
        cmt["body_anchors"] == [{"text": "PGU-2", "href": COMMENT_URL, "target": "_blank", "rel": "noopener noreferrer"}],
        f"comment safe link rendered: {cmt['body_anchors']}",
    )
    check(
        cmt["ticket_refs"] == [
            {"text": "PGU-2", "inCode": False, "inLink": False},
            {"text": "other:PGU-1", "inCode": False, "inLink": False},
        ],
        f"comment ticket refs stay clickable outside code/links only: {cmt['ticket_refs']}",
    )
    check(
        got["comment_ref_opened"] is True,
        f"clicking ticket ref inside formatted comment opens target ticket: {got['comment_ref_opened']}",
    )
    check(
        "[bad](javascript:alert(9))" in cmt["body_text"]
        and RAW_HTML[1] in cmt["body_text"]
        and RAW_HTML[3] in cmt["body_text"]
        and cmt["raw_html_nodes"] == 0
        and cmt["xss_global"] is None,
        f"comment raw HTML and unsafe links stay literal text with zero XSS: {cmt}",
    )
    check(got["dialogs"] == [], f"zero browser dialogs: {got['dialogs']}")
    check(got["errors"] == [], f"zero page errors: {got['errors']}")


def main() -> int:
    if len(sys.argv) == 4 and sys.argv[1] == "--scenario":
        print(json.dumps(scenario(Path(sys.argv[2]), sys.argv[3])))
        return 0
    if os.environ.get("SYRD1029_MUTATION_SKIP_BEFORE") != "1":
        with tempfile.TemporaryDirectory(prefix="syrd1029-browser-before.", dir="/tmp") as tmp:
            verify_before(run(tree_at(BEFORE, Path(tmp) / "before"), "b1029b"))
    verify_candidate(run(ROOT, "b1029a"))
    print(f"uat_markdown_browser_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
