# SYRD-1221: the board keeps the record of test batches

The User, 2026-12-27: every project should be able to test in batches. The rules were text (SYRD-1127); the Director
counted the tickets and kept the results in a file. This is the first part: the declaration, the record and the notice.
The program that runs a batch (SYRD-1230), the role that judges one (SYRD-1231), and turning it on (SYRD-1223) follow.

**Declaration.** `"batch_testing": {"every": 5}` in the workflow document, 1 to 99, 5 when `every` is left out. Absent is
off. `workflow_config.validate` checks it. Re-running root's provisioning packet keeps what the board has, as it does for
`board_stall` (`provisioned_workflow`).

**What counts.** A ticket in `done` with a commit. Two questions, both answered by `test_batch_pending`:

- *Is a batch due?* Tickets in no batch at all, finished since batch testing was turned on. Enough of them, or any when
  nothing is left to work on (SYRD-1244).
- *What does the next batch cover?* Tickets in no batch that passed. After a failure they go on adding up.

Each asks which tickets a batch lists, not when it began. A close that commits just after a batch started is therefore
not lost. A ticket closed again counts again only if its commit is another one than the batch tested.

**Where counting starts.** At the install or the upgrade, and again when batch testing is turned on while the board has no
batch yet. An old project is not told of every ticket it ever finished.

**What a batch covers** is written down when it starts, and grows when a ticket is closed later whose commit is already
contained in the batch's commit (exact matches immediately in the database, ancestors on the next listener pass;
SYRD-1301). The board service leaves out a ticket whose commit is built on the tested one, since it was not in what is
tested. It asks its own copy of the repository, and covers a ticket it cannot tell of: a project that squashes may record
commits that are not on main at all. A due batch never starts on a commit a finished non-cut-short batch has already
judged, while an explicit `batch-run` still does.

**States.** `running`, `to_judge`, `passed`, `failed`, and `replaced` for one that was open when the next was started. Only
`running` and `to_judge` are open, and at most one batch is. `passed` is refused while a failure is not judged, and when
the product or a test is at fault; a test that fails now and then, once judged, does not hold a batch back (SYRD-1222's
rule for a suite that passes on a rerun). Nothing leaves `passed`, `failed` or `replaced`; the failures of a failed batch can
still be judged, since the ticket may be filed later. A judged suite recorded again is to be judged again: new runs, or
another blamed commit, must not pass on what was said of the earlier ones. The earlier judgment, its commit and its ticket
stay as text.

**The notice.** The listener asks on every pass (`note_test_batch_due`), and `due_told_at` makes it once per batch. A start,
or turning batch testing off, clears it, and a notice still queued then is dropped. While work is paused nothing is
queued. One that was queued before waits (`work_pause.hold_delivery`), unlike the Director's other notices, because it
asks for work to begin. It is kept within the 200 characters the Director's pane is typed.

**Who writes.** `test_batch_writer(part)` is asked by every write: `run` for a batch, its failures and its result,
`judgment` for what was judged of a failure. Today both are the Director's. The runner and the Detective are admitted
there, each to its own part. A write can name its batch, so a runner whose batch was replaced is refused.

**Reading.** `GET /api/test-batches`, `ticket-board-read batches`, and one line at the top of `ticket-board-read director`.

**Rollback.** An older release refuses a workflow document with `batch_testing`, so a rollback across pgu1138 needs the
declaration taken out first (`schema_compatibility`). The record stays.
