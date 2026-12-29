# SYRD-1231: the Detective judges what a test batch left over

The User, 2026-12-27: "a test failure detective and commit blamer". Finding the commit can be mechanical, "but we should
still have the situation be judged". SYRD-1230's program finds the commit; this is the judgment, by a role that is engaged
only when something is left over.

**The role.** `detective`, kind `support`, with the one capability `test_batch`: detached, ephemeral, with a fallback
provider, Sonnet 5.6 at high effort on claude. Off unless chosen: `switchyard new` asks, `switchyard detective-role <project>
enable|disable` changes it later, and an upgrade never turns it on. `enable` refuses a project
that does not test in batches. The validators do not: after `batch-testing off` the role stays on with nothing to do, and
that command says so. A document has at most one, and it owns no stage. `enable` changes the workflow and starts no session:
`switchyard start <project>` does, as the command says, and until then the Director is handed the batches.

**The hand-off.** The board decides (`check_test_batch_hand_off`, asked by the listener on every pass). One notice for the
batch with all of its failures, on a cleared conversation. A batch that passes makes none, and paused work holds it.
It is sent again when the role's process is a new one, or when its turn ended more than five minutes ago and the batch
is still open. After four hand-offs, or three hours not counting a pause, the Director has it. The Director also has it
where there is no Detective, where one is turned off half-way, and when the role is not running. The commands are the same.
A notice hangs on a ticket, so on a board that has none yet the batch waits for the first one, and neither the hand-offs nor
the hours count until then.

**What it writes.** `batch-judge` for each failure, `batch-ticket` for each cause, `batch-result`. `test_batch_writer(part)`
divides the record: `run` is the program's and the Director's, `judgment` the Detective's and the Director's, and only the
Director can do both. The Detective's three writes name their batch (`--batch`)
and are taken only while that batch is to be judged and is its own (`require_judge_of_test_batch`): a late write is refused
when the batch was replaced, is over or went to the Director, and cannot land on the next one. Once a suite has its ticket,
only the Director changes its fault, commit or ticket, because the repair is already in somebody's queue.
Every other function of the database refuses this role. A test tries each of the functions
the board service may call, and this role can do exactly these three more than a role with no capability.

**A repair.** `file_test_batch_ticket` takes the suites of one cause, which must be judged, broken by the same commit and
without a ticket. The board finds the ticket behind the commit and who built it, records it as the repair's `caused by`
(SYRD-1232, so the repair's cost counts with that ticket), routes the repair there and puts it first in
that queue (`first_in_queue`): behind the work under way, before everything that waits, and still first when the Director
reassigns it. Without a known commit or an active implementer it goes to the Director's triage. The finished ticket is not
touched. `--undo` records a recommendation, and the one line to the Director then begins with it. It is for the judged commit, which
is stored with it (SYRD-1254): correcting or clearing the cause later changes what caused the repair, not what was
recommended. It stands while a judgment of the batch still blames that commit (SYRD-1277).
The repair's complexity is in `syrd-1253-repair-complexity.md`.

**The blamed commit.** `blamed_commit` is the program's and stays; `judged_commit` is the judgment's. `batches` shows both.

**The result.** `passed` when all is judged and nothing is the fault of the product or of a test, apart from a test that
fails now and then and has its ticket. `failed` needs a ticket for each fault, so the Director's line can name them.
A result the judgments contradict is refused, in either direction.

**What is known next time** is in the record: `batches` shows for each open failure what earlier batches found about that suite.

**Rollback.** An older release refuses a document with this role, so a rollback across this migration needs `detective-role
disable` and the role taken out first (`schema_compatibility`). The record and the repairs stay.
