# A batch may pass with known faults

## Why

`batch-result passed` was refused while the product or a test was at fault for anything left over. With some 1100 suites
a rare failure turns up in most runs, so a batch could be kept from passing by old faults that had nothing to do with
it, and the version to offer stayed old although the new one was no worse.

## The rule

A batch passes when every failure left over is judged, and each one at fault in the product or a test:

| Condition | How the board knows it |
|---|---|
| It fails now and then | a red and a green run of the tested commit among the failure's runs |
| It blames nothing of what the batch covers | the judged commit, the ticket and the ticket's recorded cause are none of the covered ones; where there is a base, the judged commit is one the base has |
| It has a live ticket | the ticket is open, or Done with a commit the tested one does not have |

The surroundings judged at fault pass as before. A program still passes a batch by itself only with nothing left over.

The rule is in `ticket_board.finish_test_batch`, so it is the same for the Director and the Detective, and the refusal
names each suite and why.

**What only git knows** — whether the tested commit has a fix, whether the base has a blamed commit — the database cannot
see. The board service asks its copy of the repository and says it in the transaction setting
`ticket_board.known_fault_commits`. It lists only what it can show, so anything it cannot tell counts against passing.

## Two choices worth knowing

- `--by-chance` alone no longer lets a faulty test through: the ticket asks for runs of the tested commit. A flaky test
  now also needs a ticket when the Director records the result, as it always did for the Detective.
- "What the batch covers" is read wider than the ticket commits: a blamed commit that the last passed version lacks
  counts too, since a ticket records one commit and its work may have more.

## What shows

No table changes. The faults of a passed batch are read from its failures (`known_faults`), whose judgments cannot
change any more. `batches` reads "passed, with known faults" with each suite and ticket, and says so where it names the
version to offer.

The Director's notice says `TEST BATCH PASSED, WITH KNOWN FAULTS` in the 200 characters a pane shows: first what is
asked (a recommended undo, the tickets with no implementer), then the version to offer, then as many suites as fit, each
whole with its ticket, the rest counted with `ticket-board-read batches`. Two undos or more than two tickets to route
are counted rather than named. Where the asks would still leave no room to say where the whole stands, they are said
shorter (SYRD-1277). In a later batch a failure the last
passed one carried (or an earlier one whose ticket is still open) reads "known, not new", in `batches` and in the hand-off
notice.

A batch passed before this change with a flaky test reads the same way, with "no ticket" where it had none.

## Upgrade

`pgu1154` replaces four functions with the same signatures. An older board service sends no git facts, so it can pass a
known fault only when its ticket is open and, with a base, no commit is blamed.

## Tests

`tests/batch_known_faults_board_test.py`.
