# SYRD-1336: seven suites red by chance on a slow computer

Test batch 18 saw seven suites red once and green on the rerun. Each was the suite's fault: it looked once, looked too
early, or gave up on a limit that a loaded computer passes. No save, ticket or recheck was lost.

| Suite | Why it was red | Forced order, and what main does under it |
| --- | --- | --- |
| `board_write_token_rotation_browser_test` | "A new build" arrives on the event stream before the page is drawn again, and only that redraw asks for the descriptions. | The board load after the restart is 3 s late: "the token recovered ... []". |
| `ticket_board_ui_audit_test` | It waited inside the page for a load during which that page reloads itself. | The call's answer comes 1 s after the load: "Execution context was destroyed". |
| `uat_large_paste_browser_test` | A redraw of a 3 MB message takes seconds, and `height_of` let Playwright's 30 s end the run. | The page is busy 31 s at the measurement: `Locator.evaluate: Timeout 30000ms`. Not built into the suite (31 s a run). |
| `agy_quota_hold_test` | The first hold's reset was 4 s away, so a pass in a later scenario released it and its recheck went to the ordinary sender. | A 6 s pause before that scenario: `rechecks=0`, `state: released`. |
| `detail_redraw_inputs_browser_test` | 5 s limit on the save. | The save is 6 s late: "the save never answered 'Saved.'". |
| `router_role_browser_test` | 10 s limit on a linked ticket's page. | That page's board load is 11 s late: PGU-955 not visible. |
| `ticket_board_tenant_identity_browser_test` | 5 s limit on the first card. | The first board load is 6 s late: PGU-2 not visible. |

## How the suites wait now

`tests/browser_waits.py`:

- `HANG_GUARD_SECONDS` (120) is the only limit on waiting for a thing. Where a suite expects something *not* to be
  possible (a control out of reach in the large paste), it first waits for the control to be drawn.
- `late` delays one request **inside the page's `fetch`**. A `page.route` handler that sleeps does not force anything:
  the sleep runs inside whatever call is under way (`goto`, `click`), so the wait after it starts with its limit
  unspent. The first version did that and left four suites green on main.
- `traffic` waits until no write or board load is out and the page is drawn.
- `NO_LIVE_UPDATES` removes the event stream where the live stream is not the suite's subject.

The same mistake in places batch 18 did not happen to hit is repaired too: fixed sleeps before an assertion (tenant
identity), a held save looked for after 100 ms and released before it had arrived (detail redraw), and a 1 s and a 5 s
loop inside the page (UI audit).

The run of main inside `board_write_token_rotation_browser_test` now ends after the last step it is asked about.

## What Audit's review added

- **A retry is a limit too.** The UI audit pressed Add Blocker again when no confirmation had come after 5 s. With the
  delegation answers 5.5 s or 8 s late, both presses opened one, the second covered the first, and the run ended on the
  hang guard. It is pressed once now: red on main and on the first candidate under that order, green after.
- **A replaced wait must keep what it proved.** Waiting past the quota hold's reset and grace also checked the
  deadline. The suite now moves the deadline, so it first checks what was recorded: the reset the screen named, and one
  grace after it. A grace 600 s too long, or a reset 600 s off, is red.
- The first reset is now an hour away. With 8 s added before every pass and hook the suite takes over 8 minutes, which
  a reset of a few minutes would not have outlasted by much.

Checked afterwards with every answer to every page 6 s late: the six browser suites pass. The quota suite passes with
the 8 s pauses.

## Found, not repaired: a redraw can lose a click

A redraw of the open ticket that lands between a button's press and release loses the click: no request is sent and the
page says nothing. Measured on the ticket page's Save Complexity button with the in-memory board: without a redraw, one
request; with `requestBoardReload()` between `mouse.down` and `mouse.up`, none. The page rebuilds the detail with
`innerHTML`, so this is true of every button drawn there. It needs a decision on how redraws wait for a press (pointer,
touch, drag and open selects), so it is reported to the Director rather than changed here.

A second press of a board operation's button, while the first is still being answered, opens a second confirmation over
the first (seen by Audit with slow answers). It belongs with the lost click.

`uat_large_paste_browser_test` still has two limits that are claims rather than waits: the page answers within 3 s, and
a drawn control is called out of reach once it has stayed so for 5 s.
