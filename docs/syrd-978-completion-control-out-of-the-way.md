# SYRD-978: the project-completion control is small and under the lanes

The User: "the 'Mark Project Complete' shouldn't be so prominent. it should be small and out of the way, not on top of
everything else". SYRD-924 had put its reason field, two buttons and status line in a row of their own above the lanes.

## Where it is now

A small, muted "Project completion…" button sits at the right of a footer under the lanes. It opens the same reason field,
buttons and status line in a popover just above it.

**Why a footer:**
- Wider than 900px, the page is held to the window (SYRD-722), so a footer is always on screen without scrolling and
  never above the work. It is one 31px line.
- At 900px and below, the lanes stack and the page scrolls, so the footer is the end of the page.
- The header's controls are for the lanes themselves, and at phone width they come before the lanes.
- A `<details>` inside the lanes' scroller would sit below the tallest lane on a desktop.

**Why a native popover:** the browser closes it on Escape or a click elsewhere, returns the keyboard to the button, and
puts Tab into it next. The page adds no script for any of that.

A board that doesn't have the flag shows no footer.

**Unchanged:** what marking and reopening do, who may (SYRD-976), the recorded reason, the heading's "Project complete"
badge, and the work-pause panel and its place.

## Evidence

- **`tests/project_completion_place_browser_test.py`** opens the real page in Chromium at 2560, 1440, 901, 900 and 390px
  wide, on main (9ab72c31) first. It checks the place, the size, that the lanes moved up, the keyboard, and that the
  popover is whole in the window with nothing over it.
- **`tests/project_completion_test.py`** marks complete and reopens on a real board, from the new place, and the badge
  follows.
