# The ticket page keeps its place, and says what it did (SYRD-1294)

## What happened

SYRD-1293 made what a person typed survive a redraw. Audit and the app role then
measured what the redraw still did on the ticket page:

1. **The page jumped.** A redraw put the focus back on the field used last with
   `element.focus()`, and that scrolled the page to it. Choosing a blocker, then
   scrolling up to read the body, and the next board change took the reader back
   down (measured 0 to 4428 px; the comment box 0 to 5370 before this).
2. **"Merge Into…" with no target did nothing and said nothing.** Its error was
   thrown inside a `try` whose `catch` expects the confirmation flow to have
   reported it.
3. **"Save Complexity" answered "Saved." on a line the next redraw emptied**,
   often at once.
4. **The blocked reason could name the wrong ticket.** "Add Blocker" wrote
   "Waiting on X." into the field before the confirmation. Cancelling and
   choosing Y still offered X.
5. **`blocked_by_frontend_browser_test` read the empty picker before the board's
   answer was back.** Under a held answer it could not pass.

## The change

- **Focus without a scroll** (`restoreDetailDraft`): `element.focus({ preventScroll: true })`.
  The field keeps its focus and the page stays where the reader left it.
- **Merge notice** (`frontend_script_detail.py`): a press with no target shows
  "Type the ticket to merge into first." under the field, as "Add Blocker" does. It
  stays through a redraw, goes when a target is typed, and goes when the ticket is
  left (`state.mergeNoticeFor`). Nothing is offered until there is a target.
- **Complexity answer** (`frontend_script_complexity.py`): the answer is kept in
  `state.complexityAnswer` with its ticket. A redraw shows it again. A change to
  the level, the reason or Allow Fable clears it, and leaving the ticket clears it.
  An answer that arrives after the page was drawn again (a refusal while a save
  is under way) goes on the line the page shows now, not on the removed one.
- **Blocked reason** (`frontend_script_detail.py`): the reason is computed as
  before (what the person typed, else "Waiting on X.") and passed to the
  confirmation. It is written into the field only after the board has taken the
  change, and only if the field still holds what it held when pressed: a person
  who typed while the board answered keeps that text. A cancel or a refusal
  leaves the field as it was.
- **Picker wait** (`blocked_by_frontend_browser_test`): after confirming, the
  test waits for the empty picker instead of reading it. Its answer is held
  700 ms, so the test is green with the answer held back.

## Tests

- `detail_redraw_inputs_browser_test`: scrolls to the top with the comment box
  focused, redraws, and expects no scroll (item 1). Expects the complexity answer
  to stay through a redraw and to clear on a change (item 3). Expects "Merge Into…"
  with no target to show its notice through a redraw, and to offer nothing (item 2).
- `blocked_by_frontend_browser_test`: a cancelled add leaves the reason empty
  (item 4), then the next add confirms "Blocked reason: Waiting on PGU-502.". The
  picker wait and the 700 ms hold (item 5). A held answer, released after a
  redraw and after typing: typed text stays, with an empty field and with one
  that had a reason.
- `detail_redraw_inputs_browser_test`: a refusal held until after a redraw lands
  on the line the page shows, read at the moment the answer is taken. Each of the
  level, the reason and Allow Fable clears the answer, and leaving the ticket
  clears it, and clears the merge notice too.

Each new check is red on main (the archive of 1163f7fc with these tests) and green
with its change. The held-answer checks are red on the first candidate, and four
mutants (blocked reason written unconditionally; level and Allow Fable not clearing
the answer; the complexity answer or the merge notice kept after leaving) are each
caught by one of the two suites: item 1 "a redraw scrolled the page"; item 3 "the answer did not
stay"; item 2 "Merge Into with no target said nothing"; item 4 "a cancelled add
wrote a reason: 'Waiting on PGU-501.'".

## Left as it is

- The redraw of a ticket still draws it from the board. Only what a person has
  put in, and what a button answered, is kept.
- Item 5 was not made red by the held answer on main in this check: the suite
  passed on main with the 700 ms hold. The wait for the empty picker is still the
  right condition, and the test now waits for it instead of reading it.
