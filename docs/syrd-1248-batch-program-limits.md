# SYRD-1248: limits of the program that runs test batches

Three points Audit left open on SYRD-1230, and two notes that went on saying what was no longer so.

## A batch that runs long

No time limit (the User wants none on test runs). The board decides (`test_batch_runs_long`): a running batch of the
program's, older than three times the longest run of a batch that passed, or six hours while none has, and not while work
is paused. Never before ten minutes (SYRD-1303): a quick suite that is a little slow on a busy machine is not long. The run's time is the job's own (`ran_seconds`, from `result.json`), not the time to the record, which waits
for a listener that was away and, for a batch judged later, for the judge. A batch recorded by hand has none.

The runner leaves `current.json` in the batch's folder before each command. The listener reads it and the log's age and
gives them to `note_test_batch_long`, which tells the Director once for the batch and keeps the whole text in the record
(`batches`). The pane is typed only 200 characters, so the notice says how to end the batch and where the rest is first.
Nothing is stopped.

## Reruns

A fully looked-into failure costs about fifteen reruns. After LIMIT (10) of them in one batch, each further one runs once
more on the tested commit, and once on each commit one of those was blamed on (and the one its own report names), oldest
first, and on the one before the first it is red on. Red there and not before: blamed. Red and green on one commit:
fails now and then. Anything else: left over with no commit, and the failure's line says it was not looked into. None is
dropped, and the batch's note says how many there were.

On a project with 40 suites broken by one commit of four: 600 single-suite reruns before, 240 after. Without a `rerun`
command the whole run is repeated and shared, 16 times before and after.

The limit counts failures, not causes: with many causes, the later ones are blamed only where they share a commit with an
earlier one. The Detective or the Director judges the rest, as any failure.

## Old logs

Folders come with a start, so the listener removes old ones then. The board names what may go (`test_batch_logs_old`):
run by the program and over, not among the last ten, not the last that passed, no failure unjudged. The listener removes
a folder only when it is its own: a folder of its account, not a link, whose `job.json` names this project, this number
and this batch's start. A folder put aside as `<number>.before-...` (another board of this name) stays.

## Two stale notes

- "The program cannot start a batch" was remembered until a start succeeded. It is now forgotten as soon as nothing waits
  to be started, such as after the Director ran the due batch by hand; the next due or asked run finds out again. A run
  that was asked for still waits while work is paused, so its cause is kept: the notice of it, which may not have been
  delivered yet, stands on the cause and is not made again. A listener that was just started leaves the cause of an asked
  run as it is until it has tried.
- "Done, but not in main" was renewed only while a batch could be due. It is now also renewed while the note names a
  ticket, so it goes, and the count is right, at most five minutes after main has the commit.

## Rollback

An older listener ignores the new answers: it tells of no long batch and removes no logs (`schema_compatibility`).
