# SYRD-625: the Publisher

> **Historical design and rollout evidence.** This ticket record explains why
> the Publisher was introduced and what that revision changed; it is not the
> current operating manual. Use the
> [Director skill](../skills/switchyard-director/SKILL.md#when-the-publisher-integrates),
> the live workflow and current command help before acting.

The Director used to integrate approved work by hand: fetch, check ancestry,
push `main` with a lease, refresh the board's cache, close. The Publisher does
that routine mechanically, as a workflow stage. The Director keeps the
decisions that are not mechanical.

## What the Publisher is

The Publisher is a role named `publisher`, of kind `system`. It has:

- no runtime and no pane target;
- no slot, session, onboarding prompt or template;
- no capability.

Provisioning lists it among the roles that are never processes
(`NON_PROCESS_ROLES`), so no account, pane or launcher entry is ever made for
it. Its only moves are three declared transitions, and the database lets them
be taken only through the Publisher's own functions.

The board's notify listener runs it, as the project account. That account
already publishes every role's candidates with its SSH identity. Each listener
pass checks for tickets ready in the publication stage and, when there are some
and no worker is running, starts one background worker on its own database
connection (`scripts/ticket_board/publisher_pass.py`). The engine itself is
`scripts/ticket_board/publisher.py`. It never edits a file, merges, resolves a
conflict, chooses between candidates, force-pushes or waives a gate. Since
SYRD-1137 it moves an approved change onto a newer main, when that changes
nothing about it; see [When main moved on](#when-main-moved-on-syrd-1137).

## Turning it on

```
switchyard publisher <project> enable [--dry-run]
switchyard publisher <project> disable
```

This writes the tenant's own declared workflow through workflow_manage, like
`router-role` and `documentation-gate`. Root does not run it. A board without
the Publisher behaves exactly as before.

`with_publisher` (`scripts/ticket_board/publisher_stage.py`) composes:

- **`publication`**, after Audit. It is owned by the Publisher, ungated,
  signed off by nobody, and notifies nobody. Every approval out of Audit, and
  Audit's own gate skip, now enter it. So it runs after every required code,
  documentation, inspection and Audit gate the ticket was subject to.
- **`publication_failed`**, held by the Director, who is told when work lands
  there.
- **The Publisher's moves out of `publication`**, owner-scoped, each with a
  reason:
  - `publication_published` goes to the stage Audit used to approve into, and
    the ordinary gate walk continues from there. On the shipped workflow, a
    ticket that needs the User's sign-off goes to Director acceptance and then
    User Review; any other goes to Final Sign-Off.
  - `publication_return` goes to the recorded implementer and clears every
    sign-off. The return also clears the commit, so the next candidate passes
    every gate again. On a pull-scheduled board the implementer has usually
    claimed other work by then, so serial focus diverts the return into the
    ready stage, pinned to that implementer behind the work it holds. The queue
    notice says so in the Publisher's name (SYRD-744: it used to be refused, as
    `invalid configured caller role: <NULL>`, and escalated).
  - `publication_escalate` goes to `publication_failed`.
- **The Director's answers to a failure:**
  - `publication_retry` hands the ticket back to the Publisher;
  - `publication_kick_back` returns it to the implementer, clearing every
    sign-off;
  - defer and cancel are available from both new stages.

`workflow_config.validate_publisher` holds this shape in every document. The
Publisher cannot be given a runtime, pane, slot, prompt or capability, another
stage, or another move. Nothing but publication and the Director's own moves may
reach the stage it hands on to.

## One attempt

The board journals each attempt in `ticket_board.publication_attempts`, through
functions only the listener may call (`publisher_pending`, `publisher_begin`,
`publisher_step`, `publisher_finish`; migration pgu1004; and
`publisher_rehearse`, migration pgu1109).

An attempt belongs to a ticket and its assignment round. A ticket has at most
one open attempt; within a round a re-run resumes it, and an attempt from an
older round, or for a different recorded commit, is superseded.

The journal steps are `started`, `prepared`, `pushing`, `pushed` and
`verified`. Each is recorded before the next begins.

1. **Gates.** The ticket must be in `publication`, assigned to the Publisher,
   not held, not parked, not blocked. It must have every review sign-off it
   owes before publication: each review leading into the stage whose gate is
   on. If size review is on, this exact commit must be measured with no open
   finding. A blocked or held ticket simply waits.
2. **Authority.**
   - The board must verify commits against exactly one repository. That
     repository is the trusted cache.
   - The cache's `origin` is the public repository, and the push goes to its
     push URL (`remote.origin.pushurl` when set).
   - The integration branch is the one the Publisher's own journal last
     published to on that repository (SYRD-754). The public `HEAD` must name
     the same branch; it decides only before the first publication, and never
     a `roles/...` branch. A branch that is a symbolic ref is refused. A
     changed publication target or branch is escalated, and becomes the
     target only through the Director's answer to that escalation.
3. **Trusted-cache state.**
   - The candidate must resolve in the cache to the exact recorded commit. If
     it is missing, it is fetched there by its SHA from the cache's origin.
4. **Provenance (SYRD-754).** The public tip must be the tip the Publisher
   last verified, or reached from it only by the Publisher's own journalled
   pushes, each one commit leased on the tip before it. A tip moved any other
   way is escalated as `provenance`: a role's push, a ref alias, a rewind, or
   the candidate itself already on main. The escalation names the commits
   nobody published. Nothing is pushed, the trusted cache is not brought to
   that tip, and nothing is recorded. The Director restores main and retries,
   or accepts the tip and retries; this ticket then takes exactly that tip as
   its base. Only after this check is the cache's copy of the branch brought
   up to the public tip. It is never fetched by branch name into the tracking
   ref. It is fetched into `refs/publisher/incoming` with `--refmap=` (a fetch
   from `origin` would otherwise move the tracking ref by its configured
   refspec), must be exactly the proven tip, and only then is
   `refs/remotes/origin/<branch>` moved, compare-and-swap. A branch that moved
   in between leaves the cache as it was and is escalated. The read-back after
   the push, and the cache refresh after it, are held to the same rule. At the
   start of every attempt the Publisher marks that tracking ref
   (`refs/publisher/integration`) under the cache's integration lock
   (`switchyard-integration.lock` in its git directory). The board's
   refresh-on-miss takes the same lock around its fetch: it fetches every
   branch but the marked one, waits for the Publisher at most 10 s, and skips
   the cache when the lock cannot be taken or the lock file cannot be opened. A
   refresh that ran before the mark and moved the branch off the record is
   undone by the escalation that finds it: the cache is put back to the last
   verified tip. A copy merely behind the record is left as it is.
5. **Lineage.** A candidate already on the public branch is recorded as
   published, with no push. Otherwise it must be exactly one commit (or the
   documentation pair the board recorded, SYRD-848) whose only parent is the
   public tip, or an earlier tip from which it can be moved as it is (SYRD-1137,
   below).
   Before anything is pushed, the board is asked whether it would record this
   publication (`publisher_rehearse`, SYRD-1146): it runs step 9 as it would be
   after the push, and undoes it. A refusal is escalated with its reason, and
   nothing is pushed. It is asked again for each new tip a push is tried on.
6. **Bundle.** A bundle of that one commit is built from the trusted cache, in
   the Publisher's scratch repository under
   `$XDG_STATE_HOME/switchyard/publisher/<project>/`. It must hold one head
   (the candidate) and one prerequisite (the tip), and its sha256 is journalled.
   A bundle that is missing or changed when an attempt resumes is rebuilt.
7. **Push.** The push is made from a fresh repository that holds only the
   public branch and the verified bundle:

   ```
   git push --force-with-lease=refs/heads/<branch>:<tip> <push URL> <candidate>:refs/heads/<branch>
   ```

   The lease is the compare-and-swap. The candidate's only parent is the
   leased tip, so the update is always a fast-forward; if the branch moved,
   the forge refuses the push and nothing is overwritten.

   Git runs with no global or system configuration, no inherited `GIT_*`
   variables, no prompts, and `ssh -o BatchMode=yes`. So no role's
   `insteadOf`, hook path or credential helper can redirect or change what is
   pushed.
8. **Verify.** The public branch is read back through the public URL until it
   carries the candidate, at most 5 times. The trusted cache's
   `refs/remotes/origin/<branch>` is refreshed and checked too.
9. **Record.** `publisher_finish` writes the evidence comment and takes
   `publication_published`, in one transaction. The database refuses the
   record unless:
   - the journal reached `verified`;
   - the verified commit is the ticket's recorded candidate;
   - every owed sign-off is present;
   - size review has nothing open. A commit's measurement does not grow old, and
     a moved commit is measured by the approved one: it is the same change to
     files main left alone. A finding goes to Done here, and the 10-minute limit
     on the measurement of a closing commit does not apply to it (SYRD-1146).
     Any other ticket is measured again when the Director closes it.

## Where a failure goes

Each attempt ends exactly once. Closing it is the same transaction as the
transition, so a return and an escalation exclude each other and neither
happens twice.

- **Returned to the implementer** when the candidate or its lineage must
  change. The comment carries the exact diagnostic, and every sign-off is
  cleared. This happens when:
  - public main advanced past the candidate's parent through the Publisher's
    own publication of other work, and the change cannot be moved there as it is
    (the comment gives the reason, with the paths both sides changed);
  - main kept moving during the push, three times, to tips the Publisher made,
    and the lease refused it each time (a tip anything else made is the
    `provenance` escalation);
  - main already holds everything it changes, though no commit there is the same
    change;
  - the candidate is several commits, or a merge;
  - its history differs from main;
  - it is published nowhere.
- **Escalated to the Director**, with the exact diagnostic and the repairs
  tried, for:
  - a refused credential;
  - a hook or branch-protection refusal;
  - transient failures that outlasted the retries;
  - an unusable publication target, or one that changed;
  - a public branch moved by something other than the Publisher
    (`provenance`, SYRD-754);
  - missing sign-offs or unresolved size findings;
  - anything else for which the board would refuse to record the publication,
    asked before the push (SYRD-1146);
  - a journal refusal;
  - a git helper failure;
  - a push that reported success while the public branch does not carry the
    candidate;
  - a publication the trusted cache cannot be brought up to.

## Mechanical repairs (the whole list)

- a stale or missing trusted-cache branch, refreshed by a fetch, only up to a
  tip whose provenance is proven (SYRD-754);
- a candidate missing from the cache, fetched by its SHA from the cache's
  origin;
- a missing or changed bundle, or a scratch repository git cannot read,
  rebuilt;
- an attempt that no longer matches its ticket, superseded;
- a transient remote read, fetch or push, retried at most 3 times;
- an attempt that stopped part-way, resumed from its journal and from what the
  public branch says.

Each repair is named in the evidence. None can change the candidate's SHA, tree
or parent, any sign-off or gate, or where the candidate is published. Moving a
change onto a newer main is not a repair: it has rules and a record of its own.

## When main moved on (SYRD-1137)

Audit approves a change on the main of that moment. When other work lands first,
the approved commit is no longer on the tip, and every such candidate used to go
back to its implementer for a rebase and a whole new review, though nothing in it
had changed. The Publisher now moves it itself
(`scripts/ticket_board/publisher_move.py`).

**It moves the candidate only when all of these hold:**

- it is one commit, or the documentation pair the board recorded, whose commits
  are moved together or returned together;
- its parent is an earlier tip of public main. A commit that was on main only as
  the side of a merge is not one;
- no commit on main since touched a file it changes. A rename counts as both
  names, and a change later undone counts too;
- it and main do not both touch database migrations (a file under `migrations/`,
  `migration/`, `migrate/` or `alembic/versions/`). They share no file, but their
  numbers and their order can clash, and only a person can tell;
- it applies on the new tip without a conflict;
- its stable patch-id (`git patch-id --stable`) is the same there.

**The new commit** is the approved one's own bytes with the new tree and parent:
author, author date, message and trailers are kept exactly. The committer is the
Publisher, and a signature, which would no longer cover it, is dropped. It is made
in the Publisher's scratch repository. The implementer's branch, worktree and
candidate ref are not touched. From there it is published as any candidate is: the
bundle, the push leased on the tip, the read-back.

**If main moves again during the push**, by the Publisher's own doing, the change
is moved onto that main, from the approved commit again and under the same rules,
three tries in all. Then it goes back.

**If main already holds the same change**, one commit there with the same
patch-id, nothing is pushed. The ticket goes on with the commit that is there, and
the comment says so. If main has all of it but in no such commit, the ticket goes
back, saying that.

**If an attempt pushed the moved commit and then failed**, the retry finds that
commit in the journal and on main, and records it, whatever landed on top since.

**The board** (migration pgu1107) records the approved commit, the published one,
the patch-id, the tip it came from and the tip it was moved onto, in the attempt's
journal and in the comment. `publisher_finish` accepts the published commit only
when it is the one the journal verified. The ticket's commit becomes the published
one. Every sign-off, the User's steps and the record of who produced the work
follow it.

**Audit** reviews the candidate on the parent it has, and does not kick back for the
parent alone unless the Publisher would have to return the work. The
[board guide](onboarding/switchyard-board-guide.md#who-may-do-what) has the checks.

**A return for the parent alone counts against nobody.** The board records it in
`ticket_parent_returns`: the Publisher's own, and a kick-back by Audit with no
problem to fix whose next verdict is on another base. It is no kick-back in the
complexity outcomes or a trial's figures. The results per model leave out every
return by the Publisher, and a kick-back only for a rebase. The migration
finds the earlier ones too.

**What this does not check:** two changes that share no file can still disagree. Main
as a whole is tested per batch, not here.

## Who can take the moves

A trigger (`tickets_publisher_window`) refuses each of the Publisher's moves,
and any ticket write by a caller or actor named `publisher`, unless it comes
from `publisher_finish`'s window. That window names one ticket for one
statement. So no pane, HTTP caller, relay, stalled-ticket recovery or delegated
board-UI action can take a Publisher move. The Director's narrated override is
not a Publisher move and is unaffected.

One write to another ticket is let through (SYRD-1154, migration pgu1122). When a
published ticket goes straight to Done, as a research finding does, the board
releases the tickets that wait for it in the same transaction, and writes each
one's `source_json` anew. The trigger admits that only on a ticket whose blocker
the published one was, only as the board builds it from its own rows, and only
when nothing else on that ticket changes.

## Evidence

`tests/publisher_board_test.py` runs on real boards, with real git: a bare
forge, the trusted cache as its clone, and implementers publishing at
`roles/<role>/...`. Where a case needs git to answer one command differently, a
refused credential or a dropped connection, the answer is injected around the
real git.

`tests/publisher_move_test.py` runs the same boards with a main that moved: what is
moved, each reason it is not, a main that moves during the push, a run that stopped
after it, and the figures.

`tests/publisher_command_test.py` covers:

- the composition;
- every validator refusal;
- that the Publisher is never a process;
- the command against a real projection;
- the board's own SQL validator.
