# SYRD-1171: clearing a ticket's blockers

## Problem

The Director could not remove a ticket's last blocker from the command line.

- `set-blockers <id> --blocked-by ''` without a reason was refused by the CLI: the reason is required.
- With a reason, the board refused it: "set_blockers needs something to wait on". A reason with nothing
  to wait on is a note, not a wait (SYRD-285).
- `edit-fields` cannot change `blocked_by`.

The board itself always allowed clearing. Its own comment says "Clearing -- no blockers, no reason -- is
still allowed", and `TicketBoardWriteClient.set_blockers(blocked_by=[], blocked_reason="")` worked. Only the
command line had no way to say it.

## Change

`ticket-board-write set-blockers <id> --clear`, given alone, sends `blocked_by: []` and
`blocked_reason: ""`. The request is built in `scripts/ticket_board/blocker_request.py`:

| command line | result |
| --- | --- |
| `--clear` | sends an empty list and an empty reason |
| `--clear` with `--blocked-by` or a reason | refused by the CLI: "removes every blocker and its reason: give it alone" |
| `--blocked-by X` without a reason | refused by the CLI, as before, and the message now names `--clear` |
| neither `--blocked-by` nor `--clear` | refused by the CLI: "needs --blocked-by ... or --clear" |
| `--blocked-by ''` with a reason | refused by the board, as before: "needs something to wait on"; the message names `--clear` |

Nothing is added to the board. An external or operator blocker that stands is still refused by
`apply_blockers` in SQL, which says "stands until it is released: release-external-blocker ...". So
`--clear` cannot remove one. `release-external-blocker` ends it, and then `--clear` goes through.

## Why the request lives in its own module

`write_cli.py` and `server.py` were both at the 1250-line review line on main. The file-size policy gates
growth above that line. The request logic is kept in `blocker_request.py`, and the parser and dispatch
edits are line-neutral, so neither file grows.

## Handover to the owner

Clearing a ticket's last blocker goes through `notify_ticket_owner_in_place_change`, which tells the owner
that the ticket was released and that its blockers were cleared. Resolving a blocker goes through
`notify_unblocked_dependents`, which tells the owner "New ticket for you". Both produce one `transition`
notice to the owner's role. The regression test checks that both happen, for the same kind of ticket.

## Tests

`tests/ticket_board_clear_blockers_test.py` runs against a temporary cluster, through the real HTTP server,
the write client and the CLI dispatch. It covers the CLI refusals, the three board refusals (the empty
blocker with a reason, `edit-fields` on `blocked_by`, and the external blocker), clearing a local blocker in
the API and the database, clearing after an external release, and the owner's notice.
