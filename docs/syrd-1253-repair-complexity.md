# SYRD-1253: a repair a batch files has a complexity

`batch-ticket` (SYRD-1231) sends a repair straight to its implementer, past the Router and the Director, so nobody set its
complexity. Where an ephemeral implementer's model follows the ticket's level, the repair ran on whatever the role had.

**Filing.** `batch-ticket` takes `--complexity 1|2|3` with `--complexity-reason` (or `--complexity-reason-file`), as
`create-ticket` does. The Detective's skill says to rate the repair by the Router's scale. Without the options the
repair takes the level of the ticket that caused it, and the reason says so. Where the cause has no level, or no cause is
known, the repair has none and nothing is recorded. A project that rates no ticket therefore stays as it was; there is no
separate switch to read. The User's Fable permission is never taken over.

**Who may rate what.** The level is written inside `file_test_batch_ticket`, for the ticket that function has just made.
No other function lets the Detective set one: `set_ticket_complexity` is the Director's and the User's, and refuses it.
So it can rate its own repair as it files it, and no other ticket, and not that one again. The Director changes it as any
ticket's.

**The record** is that of any rating: the level and reason, one history line (source `create`, so the catalog reads it as
the ticket's first rating), the field audit, and a comment on the ticket. It counts in the reminder about four ratings in
a row of one level, as any rating does.

**Older code.** The six-argument function stays and calls the new one with no level, so a board service of the release
before files repairs as it did, and they take the cause's level. The new service calls the eight-argument one only when a
level is given.
