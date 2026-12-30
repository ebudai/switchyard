# A complexity save leaves what was typed during it alone (SYRD-1311)

## What happened

The ticket page's "Save Complexity" sends the level, the reason and Allow Fable.
While the save is under way the person can keep typing in those fields, and the
page can be drawn again (a board change, a reload). When the answer came back, the
page wrote the sent values into every field with that key, so "two" was sent,
"two, and more" was typed before the answer, and the field showed "two" again.
The line then said "Saved." beside a value that was not saved.

Audit measured it at SYRD-1294; it is older than that ticket. SYRD-1294 repaired
the same fault for the blocked reason ("Add Blocker" and "Save Blocked Reason"),
where the field is looked up again after the board answers and takes the saved
value only if it still holds what was pressed with.

## The change

Two records, both in `frontend_script_complexity.py`, because they live for different
lengths of time:

- **The visit's record** (`state.complexityVisit`): what the person has typed into the
  level, the reason and Allow Fable of the ticket on the page, and whether a save was
  under way when they typed it. `renderDetail` drops it when it stops showing that
  ticket, which every way of leaving goes through. A comment or a User sign-off clears
  the draft (`clearDetailDraft`) and stays on the ticket, so the record is not tied to
  the draft.
- **The ticket's saves** (`state.complexitySaves`): how many are under way, and the
  newest one the page has taken. They go on after the ticket is left.

Inputs and presses are numbered in one order, so each save knows what was typed since
its own press, however many presses follow.

- **What the board will hold** is read at the press. A clear stores no reason.
- **The answer**: a field with nothing typed since the press takes the saved value and
  its record entry, which this press sent, is forgotten. A field typed in since keeps
  what it shows and stays on record, even where that is what was saved: a later press
  still under way may have sent something else. The answer is "Saved." only when every
  field shows what was saved;
  otherwise "Part saved: a field changed while the save was under way.". An answer to an
  older press than one already taken changes nothing.
- **Redraws**: what was typed during a save is put back from the record on every draw,
  until a later save takes it. The draft (SYRD-1293) keeps only what differs from the
  board the field was drawn with. A board load from before the save that arrives after
  the answer draws the old value again, a value typed back to it looks unchanged, and
  the next load drops it.
- **Answer clearing**: by `input` only. A redraw that takes the focused reason field
  away fires `change` on it, which cleared the answer the redraw was putting back.

## Tests

`detail_redraw_inputs_browser_test`, with the save held: typed before and after a
redraw; each of the three fields with no redraw and focus moved away; another ticket
opened before the answer; the ticket left or closed and opened again, with and without
typing first; a comment posted; a second press that is refused; a later press answered
before an earlier one; typed back to what the first of two presses sent; typed and put
back to what was sent; the level put back to its
old value, then a redraw, then a board that already holds the save, then a board load
from before the save that arrives after the answer; a clear.

`blocked_by_frontend_browser_test`: a held "Add Blocker" whose page is drawn again while
the answer is held, with the reason typed after the redraw. The removed field still
holds what was pressed, which is what a comparison with it would act on.
