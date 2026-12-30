# Three corners of a test batch's record and notice

Audit left these open on SYRD-1265. Migration `pgu1164` replaces three functions with the same signatures.

## A blamed commit nobody ruled on

A judgment of the surroundings needs no word on the blamed commit, and the record then says "no commit". The same
failure judged `product` or `test` afterwards without `--commit` took that for a ruling, so a batch could pass although
the record blamed one of its own commits.

`batch-judge` now asks, as it would have for a first judgment: `same`, another commit, or `none`. It asks when the
failure has a blamed commit and either nothing was judged yet, or the last judgment was of the surroundings and left no
commit. A `--commit none` given with a surroundings judgment is asked again too: the board does not keep whether it was
said or implied. A commit that was confirmed or corrected is kept, as before.

A failure judged before the upgrade is asked about again only while its last judgment is `surroundings`, since nothing new is stored.

## A recommendation to undo that no judgment supports

`--undo` records advice for one commit. It now shows, in `batches` and in the Director's notice, only while a failure of
that batch is judged `product` or `test` and blames that commit. Judging the last one with `--commit none`, another
commit or `surroundings` takes the advice away; judging it as before brings it back. Nothing stored changes. A corrected
or cleared *cause* leaves the advice as it was (SYRD-1254).

Only the Director can change a judgment once the repair is filed. A notice already queued is not reworded.

A recommendation from before SYRD-1254 whose commit was filled in from the repair's filing record or cause, not from a
judgment, is no longer shown where no judgment of its batch names that commit.

## The notice that was cut

`TEST BATCH PASSED, WITH KNOWN FAULTS` fitted its suites into 200 characters but not always what is asked before them:
with a longer project prefix or a batch number of two digits the end of `ticket-board-read batches` was lost. Where the
shortest form of the suites does not fit after the asks, the tickets to route are counted (`Route 2 repairs.`); if that
is not enough, a single commit to undo loses what is said beside it (`of PGU-1`, or the commit the cause names now),
keeping `cause changed since`. All of it stands in `batches`.

The shortest form stays within 200 up to nine commits to undo and nine repairs to route, 99 suites and a batch number of
three digits. With four, one undo whose cause changed, two or more repairs to route and ten or more suites it comes to 201.

Other notices about batches are still cut at 200 where they are long.

## Upgrade

No table changes. `schema.sql` carries the same three functions.

## Tests

`tests/batch_known_faults_board_test.py` (parts `unruled`, `withdrawn`, `fullest`, and `notice`, which also holds the
limit of 200 and the queued repair). `tests/batch_detective_board_test.py` (`rated`) holds two cases of SYRD-1253:
`--caused-by` gives the repair that ticket's level, and a level given with no known cause is kept.
