# SYRD-1324: a tap on Accept is not lost when the board draws the panel again

Batch 15 (3f1004f4) failed `tailnet_uat_browser_test` once: after the tap on "accept" for PGU-1, the confirmation did not
appear within 5 s. The log could not say whether the dialog was slow or the tap was lost, so this note records what was
forced to find out.

## What was forced

A phone-size Chromium with touch input (`Input.dispatchTouchEvent`) against the real board, the page's own
`requestBoardReload()` standing in for a board event:

| Case | Result on main (3f1a56a1) |
| --- | --- |
| Ordinary tap on a settled Accept | dialog in 0.01 s |
| Panel redrawn between finger-down and finger-up (board answer for the new panel held) | touch-up lands on "Asking the board what you can do..."; no dialog |
| Same, with the redraw awaited before touch-up | no dialog, in every run |
| Page held 6 s after the touch | the tap call itself waits for the page, so the dialog is there when the wait starts |
| Board's answer held 6 s, then tap on the Accept that appears | Accept appears at ~6 s; the tap opens the dialog |
| Natural page load, no forced redraw | the connect-time board event rebuilt the first Accept 180–300 ms after it showed, in 2 of 4 loads |

So the tap was lost in the page, and a slow page or a slow answer was not the cause. A longer wait in the test would not
have helped.

## Why a tap was lost

The UAT panel is rebuilt on every board event (`loadBoard` → `renderDetail` → `renderUatPanel`). Before this change
each rebuild showed "Asking the board what you can do..." until the board answered the describe request again, and the
Accept button did not exist during that round trip. A touch that began on the old button and ended on the placeholder
produced no click. The server sends a board event on every SSE connect, so every page load rebuilds the panel once more,
which is why the test could race it.

## The repair

`scripts/ticket_board/frontend_script_uat.py` keeps the decisions the board last gave each ticket (`uatDecisionCache`),
keyed by what `describe` computes them from (`uatDecisionKey`): the ticket's stage, assignee and advertised moves, and
the workflow. A rebuild that leaves those as they were shows the buttons in the same task, with no placeholder, so a
touch that ends after the rebuild ends on an Accept at the same place. A comment, or any other change to the ticket,
leaves them as they were. A change to any of them asks the board again.

The first version of this change keyed the whole ticket. Audit showed that a Director's comment under the finger then
still lost the tap.

After the change the forced redraw leaves the Accept button in place at touch-up, and the dialog opens in 0.04 s.

`describe` is the other side of the key: if it starts to compute the panel's decisions from something else, that must
join `uatDecisionKey`, or an open page keeps offering the old ones until it is reloaded.

## Known limits

- If the decisions themselves change while a touch is down (the ticket leaves the User's hands, or the workflow is
  changed), the new state's buttons wait for the board's answer and that tap does nothing. There is no decision left, or
  not yet one, to act on.
- With a mouse, a redraw between button down and button up still loses the click although Accept is there again: the
  browser sends no click when the pressed button has been replaced. An ordinary click works. Audit reported it to the
  Director as separate from this ticket.

## Tests

- `tests/uat_tap_redraw_browser_test.py` (new): through the tailnet stand-in and the phone's touch. Forces a redraw
  between finger-down and finger-up, as it is and with a new comment on the ticket, and holds a board answer for 6 s.
  Takes a ticket from the User and renames a destination stage, to show each half of the key is asked again. Its
  main-tree run must show the lost taps.
- `tests/sweep_requirements.py`: the new suite is host-only, like its UAT siblings (the board UI user's record must be
  root's).
- Adjacent suites as picked by `tests/sweep.py --affected --against HEAD^`.

Related: `docs/syrd-718-phone-uat-authority.md` (the phone link and its authority).
