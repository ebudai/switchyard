# The answered notice names the answer's time (SYRD-1283)

## What happened

Test batch 6, on 7b2f7490: `owner_notice_truth_test` red 5 of 5, green 5 of 5 on
the commit before.

main waits on the Director, and the Director answers in a comment without
clearing the wait. Before SYRD-1276 main was told "new comment at <time>". Since
it, main is told "director answered your wait: read its comment", with no time.

SYRD-797 put the time there for a reason: on SAPI-69 an approval and the owner's
own comment crossed, and the owner, seeing its own comment newest, took the wake
for nothing new.

## The rule

The answered notice names the comment by the time the ticket shows for it:

    PGU-69: director answered your wait: read its comment at
    2026-12-29T04:33:35+00:00, then act or clear-awaiting-role. -- Title

A newer wait's rewording keeps that time:

    PGU-69: director answered an earlier wait: read its comment at
    2026-12-29T04:33:35+00:00. A newer wait on ops stands; leave it. -- Title

The instruction and the time come before the title, inside the 200 characters a
Director's notice is cut at.

## Where

- `answer_awaiting_role` reads the time of the comment `add_comment` has just
  appended, holding the ticket's row, and keeps it in the payload as
  `comment_at`.
- `reword_overtaken_answers` takes it from the payload, not from the ticket:
  the newer wait usually brings a comment of its own.
- Both in `pgu1158` and `schema.sql`.

A notice already queued when a board is upgraded keeps its old words.

## Tests

- `tests/owner_notice_truth_test.py`: the notice after its 30 seconds, the wait
  still standing, the owner's own comment newest.
- `tests/awaited_role_answers_test.py`: the exact words of the answered and the
  reworded notices, each with its own comment's time.

SYRD-1290 changed these words to "read its comments from <time> on", so that a second
comment by the awaited role is covered too. See `docs/syrd-1290-answered-notice-reads-from-answer.md`.
