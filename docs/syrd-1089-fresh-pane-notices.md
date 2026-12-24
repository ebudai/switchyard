# SYRD-1089: a fresh Claude pane gets its notice at once, and a held one says why

## What went wrong

A Claude role started fresh for its next ticket waited about two minutes for the notice. The pane was ready and empty;
one looked stuck enough that the User resumed its old conversation by hand.

Until a provider's first turn ends, the board has only the launcher's or `SessionStart`'s word that its pane is idle.
So the activity gate also compared captures of the screen over 1.2 s, and took any change for work. In December 2026
Claude Code draws falling snow over a fresh prompt for about a minute. Each check found the screen moving
(`pane_content_changed`), and each hold doubled the wait before the next, so the delivery came long after the snow
stopped. A status line that refreshes every second causes the same hold, with no end.

## The rule now

A Claude pane is ready, whether or not its screen moves, when all of this holds (`fresh_pane_motion.py`):

1. **No turn has begun in this process.** The hooks and the process's start time prove it, and no tool call was
   recorded since.
2. **Its prompt is drawn and empty,** and no question or menu is open.
3. **No working sign:** no spinner line, no "esc to interrupt", and no "1 shell" in the footer.
4. **The footer has room to show one:** the pane is at least 50 columns wide, and the line with the permission mode is
   not cut.

2 to 4 must hold on three looks, 0.3 s apart. Otherwise:

| What the pane shows | What the board does |
|---|---|
| no prompt yet (still starting) | compares the screen, as before |
| a question or menu | holds the notice as `provider_prompt:<kind>` |
| text nobody has sent | holds it as `human_composing` |
| a working sign, a narrow or cut footer, or a turn has begun | compares the screen, as before |

A command an earlier turn of this process left running holds the notice as before. In a process that has begun no
turn, only the screen can show a command (one a person started with `!`): the board does not count a turnless
provider's child processes as work (SYRD-589). So once that screen stands still, the notice is typed, also as before.

In the first 10 s after the launcher's seed the pane is still `provider_starting`. That notice is now tried again when
the 10 s are over, not a backoff later.

**What it does not cover.** After its first turn, a Claude pane whose idle state comes only from the launcher or
`SessionStart` is still compared. While an answer streams, "esc to interrupt" is the only sign of the turn, and one
phrase of the CLI's is too little to type a notice on. A pane narrower than 50 columns is compared too, so under snow
its notice still waits: there Claude Code cuts "esc to interrupt" short, and below about 30 columns a running command
leaves the ready footer. Codex, agy and the others are also still compared: only Claude
Code's working signs were measured.

## Seeing what a notice waits for

- **`switchyard status`:** `switchyard: syrd: 1 notice waits for main's pane, 25s so far: its screen is still
  changing. The board delivers when the pane is free.` With `--json`, `waiting_notices` lists the same; the key is
  absent when nothing waits.
- **The board:** the ticket's pending delivery says it in the same words (`waiting_because`).
- **`/api/diagnostics`:** `held_by_pane`, per role.
- **The listener's log:** `Pane ... is active; requeueing notification 7 for SYRD-1 (pane_content_changed)`.

The reason is the notice's latest `gate_defer` trace. The listener writes one at the first hold, and another each time
the reason changes. The words are in `scripts/ticket_board/pane_hold_words.py`.

## Tests

`tests/fresh_pane_notice_test.py` runs the gate on screens recorded from the real Claude Code 2.1.354, and a real board
and listener on a pane that keeps moving. It runs the same start on the release before the fix, where no notice
arrives within 45 s.
