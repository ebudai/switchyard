# SYRD-1330: a mouse click on an open ticket is not lost when the page draws the ticket again

A button drawn again between a mouse press and its release gets no click: the browser sends none when the pressed
button has been replaced, even by the same button in the same place. The open ticket's page rebuilds the whole detail
with `innerHTML` on every board event, so every button there could lose its click, the UAT panel's Accept and Save
Complexity among them (`docs/syrd-1336-slow-computer-reds.md`, "Found, not repaired"; `docs/syrd-1324-uat-tap-on-redraw.md`,
"Known limits").

## Measured on main (71abef82)

`tests/detail_pointer_hold_browser_test.py` on main, with the real server, Chromium and a mouse:

| Case | Main |
| --- | --- |
| Save Complexity: page drawn between press and release | no save request (no redraw: one) |
| UAT Accept: page drawn between press and release | no confirmation |

## The change

`scripts/ticket_board/frontend_script_detail.py`, one place for the open ticket:

- A mouse or pen press that starts inside the detail holds its redraw. `renderDetail` does nothing while the hold stands
  and remembers that a draw is owed.
- The hold ends on `pointerup` (anywhere in the window), `pointercancel`, or a lost window (`blur`). The draw is then done
  in a timer, so the click that follows the release in the same gesture runs first, and the ticket is drawn once with the
  newest state: the board's answers are in `state`, so nothing that arrived during the hold is lost.
- A press that never comes up ends its hold after `DETAIL_HOLD_LIMIT_MS` (10 s).
- Touch is not held. SYRD-1324's remembered decisions (`uatDecisionCache`) are unchanged and still serve the redraw
  before a touch.

Other drawing (the board's columns and lists) is not held; it is not a button a person presses in the ticket.

## Choices, and their limits

- **Release after the click, not on it.** A redraw run from `pointerup` itself would replace the button before the
  browser sends the click. The timer is the smallest thing that keeps the click.
- **Touch stays as it was.** The acceptance keeps touch as SYRD-1324 left it. Holding touch too would give the same taps
  in the suites, but it would hold the panel while a finger scrolls; the suite pins that a touch is drawn again at once
  (`touch: redrawn while down`), so that change would be caught.
- **The ten-second limit** is a guard, not a tuning: a press longer than that, such as a long drag, gets its redraw
  while still held, and a click on a button drawn in that time can still be lost. The limit is the only way a held
  press can stop a redraw for good.
- **Pointers with the hold on.** A pointer can come up outside the window without a `pointerup` reaching it; the limit
  ends that hold.

## Tests

- `tests/detail_pointer_hold_browser_test.py` (new, host-only, registered beside its UAT siblings in
  `tests/sweep_requirements.py`): main first, from a git archive, then this tree. Cases: Save Complexity and UAT Accept
  with the page drawn between press and release; a press ended by `pointercancel` and by a lost window, which must be
  drawn again before any release; a drag that selects text while the page is drawn again, which shows the newest title;
  a ticket taken from the User while Accept is held down, which is not accepted and is drawn as its new state; a press
  never released, which is drawn again within the limit; a touch, which is drawn again while the finger is down, and whose
  tap then opens the confirmation.
- Mutants on the candidate (each run alone against the suite, and each killed by an assertion):
  - no hold;
  - redraw on `pointerup` with no timer (the click is lost);
  - no limit;
  - no `pointercancel` release;
  - no `blur` release;
  - touch held.
- The suites `tests/sweep.py --affected --against HEAD^` picks for this change are listed on the ticket with their results.
