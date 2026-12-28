# SYRD-1223: batch testing is turned on per project

The User, 2026-12-27: every project should be able to test in batches, and nobody should have to know it from a guide.
SYRD-1221 made the record, SYRD-1230 the program that runs a batch. This turns it on, and tells the roles.

**On from the start.** `switchyard new` declares `"batch_testing": {"every": 5}` (`new_project_workflow.tested_in_batches`),
unless the workflow it was given says something itself.

**Offered once.** An older project keeps what it has. pgu1145 keeps `offered_at`; `note_test_batch_due`, which the listener
asks on every pass anyway, answers the offer where nothing is declared, when work is not paused and the board has a ticket
to carry it. A board being made now is not asked: the migration settles it when there is neither a workflow nor a ticket.
Turning it on counts as answered, so turning it off later brings no second offer.

**One command.** `ticket-board-write batch-testing on|off` edits the live document through the board's own validation and
revision check, as `set-board-stall-threshold` does, so a document kept by hand is no special case. It applies at once;
`--dry-run` shows the same answer and writes nothing. `pick` is new in the declaration: the command that picks a ticket's
suites. It needs no `run`. A release before this one refuses a document with `pick`, so the migration's declaration
(`schema_compatibility`) refuses a rollback while there is one.

**Told by the board.** `ticket_test_rule` says for a ticket and a role which rule applies, by what the stage and the role
are, not by their names; `batch_rule` has the words, used for the hand-off and for the command's answer. It is read when the
notice is sent: nothing is restarted, and a guide the project has edited does not matter. An inspector, the Librarian and
the Router test nothing and are told nothing. Nor does the sentence come with a research finding or a plan ticket: those are
documents, without tests to run or runs to review. A tier of `full` replaces the rule. Only declared commands are named, so no
project hears of Switchyard's own `tests/sweep.py`. If the rule cannot be read, the notice goes out without it.

The words are short: directorctl types at most 200 characters into a pane and makes a longer notice a file to open. They
still take more than one row, so the VM kit's stand-in Codex now draws its input as Codex does, further rows indented.
Without that the listener could not read the notice back whole and never pressed Enter.

**Guides left behind.** An upgrade does not replace a guide the project has edited, nor one whose original text it cannot
find, and said so in its output only. The notice and the report keep the two apart: only the first is called edited, and of
the other they say that deleting an unedited copy is enough. It now
writes what is new to `.switchyard/provision/guides-left.md` in the project, and a list for the listener in the state
folder of the project's account. The listener tells the Director, because the upgrade runs before the new release's board
does. `guides_left_told` keeps it to once per guide and text.
