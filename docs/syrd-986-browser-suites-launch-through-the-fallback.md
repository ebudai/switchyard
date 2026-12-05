# SYRD-986: every browser suite that launched Playwright's own build now launches through tests/browser_launch

SYRD-983 found 25 browser suites that `tests/sweep.py` fails at launch on this host. The host's Playwright (1.65.3)
asks for headless-shell build 1255, only 1248 is installed, and each suite called
`playwright.chromium.launch(headless=True)` with no fallback. They died with "Executable doesn't exist" on main and on
every candidate, so in a sweep they checked nothing.

## What changed

- **The 25 suites** call `launch(playwright)` from `tests/browser_launch`. That is Playwright's own build, or the
  newest installed headless shell when that build is missing. The host's Playwright install is untouched, and the
  operator may still install the matching shell.
  - 23 of them put the repo root on `sys.path` first and import `tests.browser_launch`.
  - board_stage_strip and ticket_link import `browser_launch` at load, from their own `tests/`. Their main-first
    scenario later puts an archived tree first on `sys.path`, and that tree may have no `browser_launch`.
- **`tests/browser_suite_seams_test.py`** pins:
  - that these 25, and SYRD-983's three, launch only through the helper: no `chromium.launch(` of their own, and an
    import of `launch` from `browser_launch`;
  - that `installed_shells` searches the account's real home. A sweep's HOME is a throwaway one, so without that root
    the fallback finds nothing. The test case uses a throwaway HOME, no PLAYWRIGHT_BROWSERS_PATH, and a shell only
    under the home that `pwd` names; that shell is found and launched. A second case does the same with the shell
    only under `$HOME`.
- **The in-memory board** (`tests/ticket_board_ui_harness.InMemoryTicketBoardApp`) answers `_pg_connect` with
  `NoPostgres`:
  - **Why:** the page polls read-only status routes for project completion, the work pause and the plan, and each
    reached for a database this board does not have. ticket_board_ui_audit logged an AttributeError per poll, 36 or
    more a run.
  - **How:** each of those routes first asks whether its board function exists. `NoPostgres` says it does not, so
    each gives its own answer for a board older than it: not available, not paused, no plan.
  - **Director capacity:** it checks `hasattr(app, "_pg_connect")` and now reaches the same "no alert" answer
    through the presence check.
  - **Anything else** sent to it is refused with "the in-memory board has no Postgres to run: ...".
  - **Pinned main first:** at main, all three routes fail with the AttributeError.

## Not changed

- **Thirteen other browser suites** still call `chromium.launch` directly. They launch the system Chrome
  (`/opt/google/chrome/chrome`), which this host has, and they were not on this ticket's list.
- **ticket_board_tenant_identity_browser_test** serves its own `TenantBoardApp` and still logs the same
  `_pg_connect` AttributeErrors (42 a run). That board is not the shared harness. It could adopt `NoPostgres` in a
  follow-up.
