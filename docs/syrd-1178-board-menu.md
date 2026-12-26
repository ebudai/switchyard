# SYRD-1178: "Project completion…" is in a three-dot menu at the top right

The User, 2026-12-25: the "Project completion…" button "should be in a 3-dot menu in the top right". SYRD-978 had put it
in a footer under the lanes; this replaces that place. The footer is gone.

## What the page does

- A `⋮` button (accessible name "Board menu") in the header's top right corner opens a list. Its one entry is
  "Project completion…", which closes the list and opens the panel of SYRD-924 under the button.
- The panel, who may use it, the recorded reason and the "Project complete" badge are unchanged.
- On a board without the completed flag the entry is hidden, and with no entry shown so is the button.

## How

- `scripts/ticket_board/frontend_script_board_menu.py` holds the button, the list, their style and script.
  **A later entry** is one button line in `MARKUP_BOARD_MENU` naming its panel in `data-opens`, the panel beside the
  others, and its owner showing it and calling `refreshBoardMenu()`.
- Both the list and the panel are native popovers, so the browser closes them on Escape or a click elsewhere. The list
  is not an ARIA `menu`: it is a list of buttons reached with Tab, so it claims no arrow-key behaviour.
- Choosing an entry closes the list before it opens the panel. The browser then gives the focus back to the `⋮` button,
  which is where Escape in the panel returns the keyboard.
- The script places each popover from the button's box when it opens. On a phone the header is below the collapsed
  New Ticket bar and scrolls, so a fixed offset would be wrong there.
- The header leaves room for the button beside the heading and the first two status lines only. Padding the whole
  header wrapped its controls once more at 390px and pushed the lanes down.

## Evidence

- `tests/project_completion_place_browser_test.py`: the real page in Chromium at 2560, 1440, 901, 900 and 390px, main
  first. Top right, covers no header text, no lane moved, no footer, Enter and Space, Tab, Escape with focus back,
  click away, everything on screen, and no button on a board without the flag.
- `tests/project_completion_test.py`: marks complete and reopens on a real board through the menu.
