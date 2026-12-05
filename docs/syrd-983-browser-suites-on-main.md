# SYRD-983: why 11 browser suites looked red on main, and the two that were

SYRD-978's evidence listed 11 browser suites red on main and blamed SYRD-976's User-only gate. That came from how
they were run, not from main. Nine of the eleven are green on main when run the way `tests/sweep.py` runs them. Two
were red, for older reasons, and this ticket fixes those two.

## How they were run, and why nine looked red

SYRD-978's run wrapped every browser suite in its own `bwrap --dev-bind / / --unshare-net`. Unprivileged bwrap always
makes a user namespace, and inside it a root-owned path shows the overflow uid: `/tmp` and `/etc` read as owned by
`nobody`. The board UI user's record must be root's all the way up, so the record was refused ("the project record is
not trusted: /tmp is not owned by root"). The page was nobody's, and since SYRD-976 every one of the User's own
decisions was refused.

`tests/sweep_requirements.py` already says this, and `tests/sweep.py` runs these suites on the host, cold (`env -i`, a
disposable HOME). SYRD-976 itself declared eight of them "root-owned host files"; SYRD-815 had declared
board_write_token_rotation for "a browser". On the host all nine pass on main: board_ui_delegation,
board_write_token_rotation, router_role, tailnet_uat, uat_accept_note, uat_large_paste, uat_link,
uat_panel and user_reopen_return_rework.

**Run the browser suites with `tests/sweep.py`, never under a bwrap wrapper of your own.**

## The two that were red

**director_capacity_banner_browser_test: the test's measure, since SYRD-756.**
- It checked that the hidden banner "takes no room" as "the board starts at the scroll area's top".
- SYRD-756 put the work-pause row above the banner (47 px plus the 10 px row gap on a desktop, 88 + 10 on a phone),
  so the board starts 57 px lower by design, while the banner itself is still `display: none` and 0×0.
- It now measures the banner's own room: how far the board moves up when the banner is taken out of the page.
- The main-first run (SYRD-730's before-tree) now also shows that this measure catches the original bug: the empty
  red box moved the board by at least its own height.

**ticket_board_ui_audit_test: three layers, each hidden by the one before.**
1. **The host's Playwright** (1.65.3) wants headless-shell build 1255, and only 1248 is installed. The suite launched
   Playwright's own build with no fallback, so in a sweep it died at launch ("Executable doesn't exist").
2. **The in-memory board** (`tests/ticket_board_ui_harness.InMemoryTicketBoardApp`) has not taken the `test_tier`
   keyword the server has passed on every plain create since SYRD-836. The page's second create failed with
   "create_ticket() got an unexpected keyword argument 'test_tier'".
3. **The User's sign-off:**
   - The suite pressed a "Sign Off" button that SYRD-629 (2026-10-20) replaced with the UAT panel's Accept.
   - Once it pressed Accept, SYRD-976's gate refused it: the suite's board had no approved-user record, so the page
     was not the User's desktop.

   It now presents the desktop identity through `trust_board_ui_users(..., peer_uid=...)`, the seam the UAT suites
   use. `require_user_authority` and `user_authority_refusal` are unchanged. With a root-owned chain now required
   above its record, the suite joins the "root-owned host files" declaration.

## Shared pieces

- **`tests/browser_launch.launch`:** Playwright's own Chromium. If that build is not installed, it falls back to the
  newest installed headless shell, chosen by build number (a sort by name would pick 999 over 10000). Any other launch
  failure, a failing explicit `executable_path`, or no shell installed is raised as it was; it is never a skip.
- **Its users:**
  - `router_role_browser_test.launch` now hands over to it. The name stays, because
    `project_completion_place_browser_test` imports it in its main-first run.
  - `project_completion_test` dropped its own copy.
  - `ticket_board_ui_audit_test` uses it for both of its launches.
- **`tests/browser_suite_seams_test.py`** pins both seams:
  - every method the in-memory board shares with the real board takes every keyword the real one takes. Main first,
    from a git archive: only `create_ticket: test_tier` drifts there;
  - the launcher's fallback rules, against a stand-in Playwright that records each launch.

## Not changed here, for the Director

25 more browser suites (attachment_crop, blocked_by_frontend, board_stage_strip, director_edit,
ticket_link and others) launch Playwright's own build with no fallback. On this host `tests/sweep.py` fails every one
of them at launch, on main and on any candidate, so they guard nothing in a sweep today. Either:
- the operator installs the headless shell that this Playwright expects (`playwright install chromium-headless-shell`);
- or a follow-up moves those suites onto `tests/browser_launch`.
