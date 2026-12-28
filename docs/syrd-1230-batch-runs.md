# SYRD-1230: a program runs each test batch

The User, 2026-12-27: nobody is engaged when the tests all pass. SYRD-1221 made the record of test batches and the "due"
notice. This is the program that runs a batch and writes the record. A role that judges what is left over (SYRD-1231) and
turning it on per project (SYRD-1223) follow.

**Declaration.** `run`, `rerun` and `checks` beside `every` in the workflow document's `batch_testing`, not in a file of the
repository: the board has to know whether there is a command, since that decides between running a batch and saying that one
is due. Each is one shell line. A project without `run` gets the notice only, as before.

**Three parts.**

- *The board* (pgu1141) decides. `next_test_batch_run` names what to run now, or nothing: a run asked for
  (`batch-run`) before one that is due; nothing while a batch runs or work is paused; a due one not while an earlier batch
  is unjudged, because it would take its place. `record_test_batch_run` decides what a result means.
- *The listener* (`batch_runs`) starts the job and gives its result to the board, on a thread of its own, so no notice waits.
  It writes only through `start_test_batch_run` and `record_test_batch_run`, and only batches it started.
- *The job* (`scripts/test_batch_runner.py`) runs the commands. It is told nothing of the board, and leaves `result.json`.

**Where it runs.** `systemd-run --user`, as the project's account: outside the listener's unit, so a restart of the listener
does not end it, and under no pane, so no role's notices are held for it. The CPU weight is the default one but named, because
the unit then has a cpu controller, which a suite here needs. Settings of the board, the database and a pane are taken
out of the commands' environment. Every commit gets a repository and a clone of its own, reset before each command, so
neither main moving nor an earlier command shows in a result.

The version is main as the board's copy of the repository has it, after the listener's own refresh worker was asked to fetch
(SYRD-872: nothing else fetches there). Stopping the job ends everything it started, a command in a session of its own too,
because systemd ends the unit's whole cgroup.

**Never passed by mistake.** A result counts only when it is `complete`, which is written at the very end, and carries the
start time of this very batch. Anything else is *cut short*: that batch is recorded as failed and the same commit is asked
for once more; the second time in a row it is to be judged. A listener that comes up finds the batch still open and looks
for its job; when systemd does not answer, it concludes nothing. A result the board refuses is cut short too, or it
would be offered on every pass.

**Told apart.** The first run counts among five on the tested commit. The commit to blame is the one the project's own report
names, or the first bad one by halving the commits since the base, each tried once. It is believed only when it is red
five times and the commit before it never is: that one was seen green, or `rerun` said with 66 that it does not have the
suite. A run that came to no result says nothing of a commit; the search passes it over, gives up after three, and then no
commit is blamed. Red and green on one commit ends it: the suite fails now and then, and no
commit is blamed. A test that fails every second time is taken for a break only when it is red five times running, once in
32, and then still has to be green on the commit before five times running.

A program that crashes has failed, whatever it reported. Only SIGKILL, SIGTERM, SIGINT and SIGHUP come from outside: such a
run came to no result and is repeated once, and the batch's note says so when the second one passed.

**Where it cannot run** (no user manager, not the project's account, no main branch) the listener gives the board the reason
(`note_test_batch_cannot`). `batches`, the Director's line and `batch-run` show it, and a run asked for, which would wait for
good, is answered with one notice.

**Noise** is what the project's own command shows to be noise. `tests/sweep_batch.py` calls two things that: a suite that
declares itself sensitive to load and passed alone, and one whose checks passed while live files changed under it. A suite
that failed its own check and passed on a rerun is not noise.

**This repository's command** is `tests/sweep_batch.py`: the sweep, then what a sweep in a job leaves out. Suites that need a
role pane run in a tmux server on a socket of its own, and the ones that need root as root of a user namespace with a
second account to give files to. A sweep that dies ends it with 75, since that says nothing of the tests, and a suite the
sweep never takes (`vm_kit_test`) is named in the batch's note. `check-move` ends with 75 when its VM did not boot, 125 without `/dev/kvm`.

**Rollback.** An older release refuses a document with `run`, so a rollback across pgu1141 needs the commands taken out
first (`schema_compatibility`). `every` can stay.
