# A comment by the awaited role answers a wait (SYRD-1276)

## What happened

SYRD-1273, 2026-12-28. The Director asked the Librarian with
`request-dependency --role librarian` at 14:14, and the Librarian answered in a
comment at 14:18. It was reminded at 14:19 and 14:29, and the Director was told
of an "Unresolved handoff" at 14:44.

A wait ended when the awaited role acted, and a comment was no act. Outside the
Documentation stage the Librarian can do nothing else.

## The rule

A comment by the awaited role, made **after that wait's notice was sent to it**,
is an answer.

| | Librarian | Any other role |
|---|---|---|
| The wait | ends | stands until it acts or the wait is cleared |
| Reminders at 5 and 15 minutes | stop | stop |
| Director's escalation | none | 30 minutes after that role's **last** comment |
| The ticket's owner (the Director in a stage of the Director's or the User's, and where the awaited role is the owner itself) | told once | told once |

- **The notice to the owner** reads "`<role>` answered your wait: read its
  comments from `<time>` on, then act or clear-awaiting-role" (for the
  Librarian, "then act; the wait has ended"). `<time>` is the time of the
  answer's first comment, so the owner reads every comment the awaited role
  makes before it looks (SYRD-1290; SYRD-1283 had named the one comment, and
  the time came with it). It goes to the Director in a stage of the Director's or the User's, and where the awaited role is
  itself the owner; a Director that waits on itself is told nothing. The instruction comes first, because a Director notice is
  cut at 200 characters.
- It replaces the ordinary "new comment" notice for that one comment. It has its
  own queue key, so a later comment's notice does not overwrite it unread.
- **Held for 30 seconds**, except a Librarian's: a role often comments and then
  clears the wait. A clear inside that moment drops this notice and sends only
  its own "the wait on `<role>` was cleared" (SYRD-697, SYRD-797). The listener
  drops it too whenever no wait stands any more.
- **A newer wait** can start before the notice is read: the role passes the wait
  on, or the owner asks a follow-up. The unread notice is then reworded - "
  `<role>` answered an earlier wait: read its comments from `<time>` on. A
  newer wait on `<role>` stands; leave it" - at a new revision, and the listener sends an
  answered notice only while the wait its words speak of is the one standing.
- **Asked back**: where the newer wait names the notice's own reader, the notice
  is dropped instead. That wait's hand-off tells the reader to read the ticket
  and act, and nothing may tell it to leave the wait.
- **Asked again** after an answer, `request-dependency` starts a new wait: the
  role is told and reminded anew. Without this a follow-up question would be
  recorded and sent to nobody.
- A comment made before the role was told answers nothing.
- A held review that its owner has approved waits for whoever takes the ticket
  next, not for an answer; a comment there is an ordinary one, and its reminder
  does not say otherwise.
- An escalation already sent is not sent again.
- Nobody answers: nothing changes.

The step-1 to step-3 reminders end with what a comment will do; where the
Director is awaited on its own ticket, that nobody else is there to tell.

## Where

- `answer_awaiting_role` (`pgu1155`, and `schema.sql`), called by `add_comment`.
  "Told" is read from `notification_trace`: a `send` or `send_unconfirmed` for a
  notice enqueued with this wait's `awaiting_since_at`.
- `ticket_notification_state.awaiting_answered_at`: the awaited role's last
  answer. It belongs to a wait only if it is not older than the wait's start, so
  nothing that clears or replaces a wait has to reset it.
- The unsent reminders are deleted and the escalation row moved, at a new
  revision, so a listener already holding it cannot discard the new version
  (SYRD-159).
- The listener (`notification_eligibility.py`) asks the same before it sends a
  reminder, for one claimed before the answer.

## Limits

- A ticket queued behind its implementer's active one tells its owner nothing
  (SYRD-582) until it takes up the slot. Its answer is held there, and told once
  then, behind the hand-over; the escalation is held too (SYRD-1309, see
  `docs/syrd-1309-queued-wait-answer.md`).
- The comment must come through `add-comment`. A comment a transition writes
  already ends the wait by moving the ticket.
- A role that comments in the few seconds between receiving the notice and the
  listener recording the send is not counted; its next comment is.

## Test

`tests/awaited_role_answers_test.py`: the real listener on production-built
boards, main first, then this tree fresh and upgraded from main.
