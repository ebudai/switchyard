# Attach crop closes only the picture it came from (SYRD-1284)

## What happened

Test batch 6, on 7b2f7490: `attachment_crop_browser_test` red once, green on the
rerun. Its log shows the crop test clicking the new crop card before the page had
finished "Attach crop", so the picture the test opened was closed a moment later.

## Cause

`attachCurrentCrop` sends `crop_attachment` and waits for the answer. When the
answer comes it closed whatever picture was open at that moment, not the picture
the crop was cut from. A person who opened another picture while the answer was
on its way lost it, and the crop test hit the same race.

## The rule

The page closes the picture only if it is still the one the crop was cut from:

    const entry = state.lightboxEntry;      // before the await
    await updateTicketAction(...);
    if (state.lightboxEntry === entry) {    // after the await
      closeImageLightbox();
    }

`openImageLightbox` makes a new entry object every time, so a person who closes
and reopens the same picture keeps that picture open when the answer arrives.
The crop state is cleared by `closeImageLightbox` only in that same case, so a
crop started on another picture is left alone.

## The test

- `run_browser_check` waits for the page's own "Attached crop to PGU-531." before
  it reads the ticket or clicks the crop card, instead of the server's ticket field.
  It then asserts `#imageLightboxOverlay` is hidden: the picture the crop was cut
  from must close.
- `run_held_answer_check(playwright, reopened)` holds the `crop_attachment` request
  (Playwright route), closes the picture, opens the `reopened` picture, releases
  the answer, and asserts that picture stays open and its caption does not name a
  crop. It runs twice: with `attempt-001__render-other.png` (a different picture),
  and with `attempt-001__render-original.png` (the picture the crop was cut from,
  closed and reopened by hand). The second run covers the rule that a reopened
  picture is a new open and stays open.

Red on main (base 4229f498): `AssertionError: the other picture was closed by the
crop's answer`. Green on the candidate.

Mutants, each run against the repaired test:
- the unconditional `closeImageLightbox()` put back: `AssertionError: the other
  picture was closed by the crop's answer`, in the different-picture run. The
  crop-picture assertion in `run_browser_check` passes, since the picture the crop
  came from does close.
- the page's identity check replaced by `if (false)`: `AssertionError: the picture
  the crop was cut from stayed open`, from `run_browser_check`. The crop leaves its
  picture open every time.
- the identity check compared by `path` instead of entry identity: `AssertionError:
  the other picture was closed by the crop's answer`, in the reopened-same-picture
  run. The different-picture run stays green, so the second run is what catches it.

Each is killed by an assertion, not by a crash. The `if (false)` run also logs a
BrokenPipeError from the server writing to a browser the failing test had already
closed; the assertion is the failure.

## Where

- `scripts/ticket_board/frontend_script_core.py`: `attachCurrentCrop`.
- `tests/attachment_crop_browser_test.py`: the two cases above.
