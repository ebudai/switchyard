# What is put into a ticket page survives a redraw (SYRD-1293)

## What happened

Test batch 8, on 4229f498: `blocked_by_frontend_browser_test` red once, green on
the rerun. The page draws an open ticket again from nothing whenever anything on
the board changes. A draft field survives that; the blocker picker was not one,
so a choice just made was gone, and "Add Blocker" then did nothing and said
nothing.

## The inputs of the ticket page

Everything a person fills before pressing a button, on main:

| Input | Survived a redraw |
| --- | --- |
| Comment, and its Urgent tick | yes |
| Parent ticket, title, merge target | yes |
| Blocked reason, implementation, audit notes | yes |
| UAT message | yes |
| Blocker picker | **no** |
| Complexity level, reason, Allow Fable | **no** |
| Attachment Set, Set #, Label | **no** |

The seven that did not now do: each is bound with `bindDetailDraftField`, the
same small change. None is left over. The toggles in the tag row act as soon as
they are clicked, and the confirmation dialog is outside the redrawn page.

## The rules

- A redraw of the same ticket keeps the value. Opening another ticket, or closing
  the page, drops it, as for every draft field.
- A chosen value that the list no longer offers (the blocker was finished
  meanwhile) gives way to the list's first, empty, entry.
  `setDetailDraftFieldValue` does this for any select.
- Binding a field would also keep it after its button had worked, which the
  redraw used to empty. So success empties it: the blocker picker after "Add
  Blocker", the three attachment fields after an attach (chosen, dropped or
  pasted), and the complexity fields go back to what the board says after "Save
  Complexity". A cancelled or refused action keeps what was set.
- "Add Blocker" with nothing chosen says "Choose a ticket to add as a blocker
  first." under the picker. Not on the status line: that line is in the left
  panel, behind the ticket page. The notice stays through a redraw, and goes
  when a ticket is chosen or the page is left.

## Tests

- `blocked_by_frontend_browser_test`: choose, redraw, press; the notice; a
  blocker that was finished meanwhile; another ticket; a cancelled
  confirmation. Its wait for the second load at the start is gone.
- `detail_redraw_inputs_browser_test`: fills every input the page offers,
  redraws, and compares; it names the inputs it expects, so a new one that is
  not kept fails it. Then another ticket, a refused and a saved complexity, and
  a failed, chosen and pasted attach.

A redraw in these tests first lets a load already in flight finish. That load
may have been fetched before the fake board was changed, and it would satisfy
"the page was drawn again" with the old board.

Both are red on main (3ea21089): `the redraw lost the choice`, and `lost by a
redraw`, naming exactly the seven inputs above.

## Left as it is

- "Merge Into…" with an empty target does nothing and says nothing: its error is
  thrown into a `catch` that expects the confirmation flow to have reported it.
- "Save Complexity" answers on a line that the next redraw empties.
