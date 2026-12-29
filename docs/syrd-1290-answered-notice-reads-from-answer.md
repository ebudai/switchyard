# The answered notice reads from the answer's first comment (SYRD-1290)

## What happened

Found by Audit at SYRD-1283. app waited for audit. audit commented "I will look
now.", then "Approved: do step 3." before app was told. The notice named the
first comment only, so app, reading that one, never saw the approval, and
nothing told it of the second.

## The rule

The answered notice, and the words a newer wait rewords it to, name the time
from which to read, not one comment:

    PGU-69: audit answered your wait: read its comments from
    2026-12-29T04:33:35+00:00 on, then act or clear-awaiting-role. -- Title

    PGU-69: audit answered an earlier wait: read its comments from
    2026-12-29T04:33:35+00:00 on. A newer wait on ops stands; leave it. -- Title

The time is the answer's first comment, which `answer_awaiting_role` reads
when `first_answer` holds: it is the first comment the awaited role makes after
it was told of the wait. So whatever the awaited role adds before the owner
looks is covered by the same notice. No further notice is sent for a later
comment of the same answer, as before.

## Where

- `answer_awaiting_role` and `reword_overtaken_answers` in `pgu1168` and
  `schema.sql`. Only the words change; the payload keeps `comment_at`.
- A notice already queued when a board is upgraded keeps its old words, as
  SYRD-1283's did.

## Tests

- `tests/awaited_role_answers_test.py`: the answered and reworded notices read
  "from <time> on" with the first comment's time; Audit's second comment is
  later than the time named and sends no notice.
- `tests/owner_notice_truth_test.py`: the Director's answered notice after its
  30 seconds, with main's own comment newest.
