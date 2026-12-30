# SYRD-1323: an older board does not stop the listener's pass

SYRD-1309 (88beb286) added a read of `ticket_board.serial_queue()` to the awaited-role check in
`notification_eligibility.py`. Only one of the two reads of that function checked first whether the board had it.
A board from before pgu977 has no such function, so the query raised `UndefinedFunction` and ended the listener's
whole delivery pass. A real deploy applies the migrations before the listener starts, so a live board should not
meet this; the listener's other reads already look first with `to_regprocedure`, and this one must too.

## What changed

- `NotificationEligibility._serial_queue_present(conn)` asks `to_regprocedure('ticket_board.serial_queue()')` once per
  delivery pass and keeps the answer. `NotificationEligibility.begin_pass()` clears it; the listener calls it in
  `process_due_notifications` right after `activity_hold.begin_pass`. The two reads of the function share this one
  look.
- The awaited-role query takes its escalation clause from whether the board has the queue. With the queue, the text is
  the SYRD-1309 clause unchanged. Without it, the clause is the pre-SYRD-1309 one: nothing is queued behind anything
  on such a board, so its escalation is decided as before.
- `tests/queued_wait_answer_test.py`: `tree_at` returns `fixture_processes.keep_historical_panes_with_their_child(into)`,
  as the other suites that unpack a historical tree do (SYRD-1252), so the router helper's panes die with their child.
- `tests/bounded_run_killed_harness_test.py` (SYRD-1310, already on main): its one `Popen` in the forced-order case
  named neither stdout nor stderr, which the process-start guard's R2 rule refuses. It now sends both to DEVNULL. It
  writes only files, so nothing it checks changes.
- `tests/execution_lease_interrupt_test.py`: its stand-in listener runs `process_due_notifications`, so it now carries
  an `eligibility` with `begin_pass`, as the real listener does.
- `tests/notification_eligibility_boundary_test.py`: `_serial_queue_present` is listed with the class's private methods
  (a new helper, not one moved from the listener), and GOLDEN moves. Decisions and logs of all 56 rows are unchanged
  against main, checked by dumping both trees' output with the call lists set aside. The one trace that differs is the
  awaited-role row: it now asks for the published order once, and records the no-queue variant because the test's
  connection answers that probe with nothing.

## Evidence

- Red on main (before the edit): `operator_wait_test` raised `UndefinedFunction: function ticket_board.serial_queue()
  does not exist`; `standin_process_guard_test` reported `tests/queued_wait_answer_test.py` and
  `tests/bounded_run_killed_harness_test.py`.
- After the edit, `sweep.py --against HEAD^` over 111 suites (the suites that use the changed functions, the
  whole-tree guards, and every suite that builds an older schema and drives the listener): 110 pass. The one red,
  `execution_lease_interrupt_test`, was the stand-in listener above; after that fix it passes (26 checks).
- `operator_wait_test`, `queued_wait_answer_test`, `awaited_role_answers_test`, `standin_process_guard_test` and
  `notification_eligibility_boundary_test` are green.
