# Switchyard Board Guide

How to use the ticket board and `directorctl`. This is the **mechanics** doc: what the
stages are, who may move a ticket where, and how to read and write from a pane.

For *why* the system is shaped this way, see
`adversarial-collaborative-methodology.md`. For how to run the pipeline as director,
see `switchyard-director-guide.md`. For deploying and operating the board service itself,
see the Switchyard source checkout's `docs/ticket-board-service.md`.

This guide is project-agnostic. Examples use `PGU-123`; your project has its own prefix.

**Use the live contract for exact actions.** The stage table and examples below
explain the shipped workflow, but a tenant can declare another one. For a real
ticket, `workflow_actions` is the authoritative list of legal moves; for the
whole project, read `$TICKET_BOARD_URL/api/workflow`. Command names, flags and
defaults come from the installed command's `--help`. The Switchyard source
checkout's `docs/llm-operations.md` is the compact retrieval index for these
surfaces; `docs/documentation-map.md` routes human operators by task.

---

## The model

One board per project. Every piece of work is a ticket. A ticket lives in exactly one
**stage**, is assigned to a **role** or explicitly unassigned, and moves between stages
only along declared **transitions**. Nothing moves by editing a field — movement is
always an operation with a name, and the board records who performed it.

Roles are per-project. A typical set: `director` (coordinates, reviews, merges), one or
more implementers, `audit` (verifies), `inspector` (visual review), `user` (the
human), and optional support roles. Conventional implementer names are `main` for
core/domain implementation and integration, `ops` for environment, services, tooling,
and infrastructure, `app` for application/UI work, `research` for investigation and
design support, and `perf` for measurement and performance work.

To add an implementer role after a project exists, use the Switchyard source
checkout's role command instead of editing the provision files by hand. It is for a
project whose workflow is table rows, one made before `switchyard new` declared a
workflow for every project. On a project that declares its workflow, which is every
project made since, `add-role` changes nothing and names that project's path: a pool
worker through `switchyard worker-pool`, or a role added to the workflow document and
applied with `ticket-board-workflow apply`.

```bash
switchyard add-role <project> <role> --cli codex
```

The command appends the launcher role, creates the role worktree, expands the
board's assignee/caller/workflow role registration, restarts the tenant board to
load the new role environment, and starts the new role's tmux session. Generated
layouts extend automatically for the new visible role. Hand-maintained or
unrecognised layouts are protected: if the requested visible slot does not
exist, the command refuses before changing the project and tells you to either
use `--detached` or pass `--relayout` to replace the existing layout with a
fresh generated layout. A newly created visible slot appears in the terminal
window after the project window is relaunched; the command does not reshape a
running Konsole window in place. For example, `switchyard add-role mefp ops
--cli codex --relayout` adds an `ops` implementer that can receive
implementation tickets and call implementer operations, regenerating the layout
only because `--relayout` gives explicit consent. Existing roles are left
running.

To move the final close after sign-off to an existing role on a project whose workflow is
table rows, use:

```bash
switchyard set-vcs-close-role <project> <role>
```

The role must already exist in that project. The command inserts the generated
`VCS` stage before `Done`, changes `mark_done` to that role, updates the board
unit's operation-role environment, and restarts the tenant board. It is not
available for the built-in `pgu` board. On a project that declares its workflow, it
changes nothing and names the path: add a copy of `director_review`'s stage entry
after it, with its name, label and owners (the role) changed; replace the Director's `mark_done` from `director_review`
with the Director's `route` to that stage; add `mark_done` from it to `done`, with the
role as its actor; give the Director the same `defer` and `cancel` from it; and apply
the document with `ticket-board-workflow apply`.

---

## The shipped pipeline

| Stage | Board label | Who owns it |
|---|---|---|
| `draft` | Draft | — |
| `backlog` | Backlog | — |
| `analysis` | Triage | director |
| `research` | Research | the research role: a Researcher or a named implementer (optional) |
| `research_review` | Research review | audit (optional) |
| `in_progress` | Implementation | implementers |
| `documentation` | Documentation | librarian or director (optional) |
| `inspection` | Inspection | inspector |
| `audit` | Audit | audit |
| `publication` | Publication | publisher (optional) |
| `publication_failed` | Publication failed | director (optional) |
| `dat` | DAT | director |
| `user_review` | UAT | user |
| `director_review` | Final Sign-Off | director |
| `done` / `cancelled` | Done / Cancelled | terminal |

The common shipped path is **backlog → analysis → in_progress → audit →
director_review → done**. Treat it as orientation, not permission to take a
move absent from the ticket's live actions.

`inspection`, `audit` and `dat` are **gated**: a ticket only enters them if the
corresponding flag is set, otherwise it skips straight past. `user_review` uses the
same UAT gate on the post-DAT path, but the director may also route an analysis
ticket there when the user needs to answer a question.

| Stage | Entry gate | Skips to when unset |
|---|---|---|
| `documentation` | `needs_documentation` | `inspection` (or wherever submissions went) |
| `inspection` | `needs_inspection` | `audit` |
| `audit` | `needs_audit` | `dat` |
| `dat` | `needs_user_signoff` | `director_review` |
| `user_review` | `needs_user_signoff` | `director_review` |
| `research_review` | `needs_audit` | `analysis` |

`research` and `research_review` exist only where the project runs the optional
research stage (`switchyard research-stage`), and `research_review` only where it
also runs Audit. `research` has no entry gate: the Director starts a research ticket
with `start-research` once its brief is written. See `switchyard-researcher-guide.md`.

The optional **plan gate** (`switchyard plan-gate`) adds no stage. It adds the
`plan_change` gate, which marks a **plan ticket**: the only kind of ticket whose
candidate may change the project's implementation plan. A plan ticket takes the ordinary
path (the plan owner implements it, Audit reviews it, the User approves it, the Director
closes it), and a plan ticket needs Audit's sign-off and the User's acceptance before it
is closed. On a plan-gated
board, every other ticket enters Implementation only once it names a deliverable of the
approved plan, or is marked unplanned with a reason. See `switchyard-plan-guide.md`.

Set those flags when you **create** the ticket (`--needs-audit`, `--needs-inspection`,
`--needs-user-signoff`). The director can adjust gate flags later with `edit-fields`;
other roles are restricted.

---

## Who may do what

Permissions are enforced in the database, not just the UI. An operation you are not
entitled to perform is refused with an error naming the constraint — that refusal is the
system working, not a bug to route around.

**Implementers** (`main`, `app`, `ops`, …)
- `start-work` — backlog/analysis → in_progress
- `submit-to-audit` — in_progress → audit (with `--commit-hash`)
- `submit-to-inspection` — in_progress → inspection
- `implementer-kick-back` — in_progress → analysis, when the ask is not implementable
- `submit-to-audit-without-commit` — in_progress → audit, for FINISHED work that
  produced no commit; requires `--reason`, which is recorded as an attributed
  comment so audit sees the claim. Use this rather than borrowing a hash from
  unrelated work
- `request-commit-exempt` — in_progress → analysis, to hand the ticket back for
  a decision about whether it needs a commit at all. Note it UNASSIGNS the
  ticket: it is for "this needs rethinking", not for "this is done and there is
  no diff"
- `file-bug` — create a defect ticket without going through the director. The new ticket
  is linked to the source ticket and lands in `analysis`.

**Audit**
- `audit-sign-off` — audit → dat (or → director_review when the DAT gate is unset)
- `audit-kick-back` — audit → the work's substantive origin (SYRD-673, SYRD-719): the
  implementer who submitted it, or the designer whose draft it is. The Librarian's
  documentation commit is a layer on top of that work, never its origin. Review stages
  and the Director's stages pass a ticket on without changing its origin. This is the
  default, and the only return for any finding that is not documentation-only: code,
  tests, configuration, executable examples, embedded CLI help or usage text, security,
  and any mix of documentation with one of those. It clears the Documentation sign-off
  too, so the resubmission passes the documentation gate again. The ticket's
  `audit_return` says where the kick-back goes and how the ticket entered Audit. When the
  board does not know the origin, or the workflow no longer lets the work go back there,
  the kick-back is refused and nothing moves: ask the Director with `request-dependency`,
  who records the return with `set-audit-return`, then kick back as usual.
- `audit-documentation-kick-back` — audit → documentation, where the project runs the
  documentation gate: a documentation-only finding, which the Librarian can resolve by
  changing prose a person reads, goes back to the Documentation owner the ticket passed,
  on the exact candidate you audited, with your findings as the required `--reason`. It
  clears Audit's and Documentation's sign-offs. You choose it explicitly; the board never
  infers it from the wording, the files or who made the last commit. It is refused, and
  nothing moves, unless the ticket passed Documentation with the revision you reviewed
  and that stage and owner still take work. `audit_return.documentation` says where it
  goes, or why not. When in doubt, use `audit-kick-back`.
- `restart-attempt` — audit → the implementer, instead of a kick-back (SYRD-1262): the attempt
  misses the point or is broken throughout, so repairing it is not worth it. Never for a list
  of findings, which go back with `audit-kick-back`. The ticket is done again from main, in a new
  session on a stronger model. The required `--reason` says what is wrong with the attempt as a
  whole; the new session gets it, is told where the old attempt is, and need not use any of it.
  It takes `--problems` and `--review-effort` as every verdict does. A second time, or where no
  stronger model is left, the ticket goes to the Director in `analysis`. The Director can do the
  same while a ticket is in Implementation or in a review. It works on every ticket, whatever
  model it ran on, and says nothing of that. The pane that made the attempt cannot submit it any more.
- `research-sign-off` / `research-kick-back` — where the project runs the research stage:
  research_review → analysis, when every claim in the finding is backed by what was run or
  cited; or → research, with what is missing as the required `--reason`. You review the
  finding's evidence, not its style.
- Where the project runs the plan gate, a plan ticket (its `plan_change` gate on) is
  reviewed with the ordinary `audit-sign-off` / `audit-kick-back`, but as a **whole plan**,
  not a diff, against the plan checklist in `switchyard-plan-guide.md`. A plan finding on
  any other ticket (a board comment saying its candidate changes the plan file) is a
  kick-back: plan changes go through a plan ticket.
- `file-bug` — create a defect ticket without going through the director. The new ticket
  is linked to the source ticket and lands in `analysis`.
- Audit **cannot** re-assign or route. It is a gate, not an implementer, and it is
  deliberately not an owner of any implementation stage.
- **Review the candidate on the parent it has (SYRD-1137).** Where the project runs the
  Publisher, main having moved on is no reason to kick back: the Publisher puts the approved
  commit on the new main itself. Kick back for the parent only where it would have to return
  the work anyway:
  - main changed one of the candidate's files since;
  - the candidate and main both touch database migrations;
  - it does not apply on the new main without a conflict;
  - its parent was never a tip of public main;
  - it is several commits, other than the documentation pair the board recorded.

  `git fetch origin`, then compare `git diff --name-only <parent> <candidate>` with
  `git log --format= --name-only --no-renames <parent>..origin/main` (use the integration branch's
  name). `git merge-tree --write-tree --name-only origin/main <candidate>` names conflicts.
  Say in the reason which case it is, and answer `--problems 0` when you found nothing else
  to fix. Main as a whole is tested per batch, so an unrelated commit there is no reason to
  rerun suites either.
- Audit verifies the implementer's recorded test evidence and runs focused checks of its
  own; it reruns the complete suite only for a reason it records first. See **Test
  evidence** below.
- **Review measurements (SYRD-1082)**: every Audit verdict (`audit-sign-off`,
  `audit-kick-back`, `audit-documentation-kick-back`) needs `--problems N`, how many
  problems must be fixed (`0` for none; a parent that main has left behind is not a
  problem, and such a return counts against nobody), and
  `--review-effort less|normal|more`, this review's effort compared with what is usual for
  a ticket of its complexity level. Without both, the verdict is refused and nothing moves.
  They measure how much review tickets need, and are not shown in the ticket.
- **Complexity calibration (SYRD-1036, SYRD-1037)**: on both `audit-sign-off` and
  `audit-kick-back`, pass `--needed-complexity 1|2|3` (and optionally
  `--needed-complexity-reason-file PATH` for a one-line calibration reason) to record
  the complexity level the ticket actually needed (1 = straightforward/mechanical,
  2 = moderate design/cross-module, 3 = hard/subtle reasoning; based on reasoning
  demand, not diff size), including for unrated tickets so the project calibrates both
  ways (fit, too high, too low, and unrated). These verdicts feed the searchable
  complexity catalog (`ticket-board-read complexity-catalog`), from which the board
  attaches up to 5 similar past cases to Router's hand-off. On `audit-kick-back` only,
  when insufficient reasoning caused the kick-back (rather than missing tests or
  scope), also pass `--raise-complexity --raise-complexity-reason-file PATH` to raise
  the ticket's complexity by +1 (maximum 3; refused if already at 3 or on
  `audit-sign-off`). The Director can adjust or undo the raise. Reviewers themselves are
  never driven by complexity.

**Inspector**
- `inspector-sign-off` — inspection → audit
- `inspector-kick-back` — inspection → in_progress

**Librarian** (or the Director, where the project's documentation gate has no Librarian)
- The `documentation` stage exists only where the project runs the optional documentation
  gate, and a ticket enters it only when the Director turned its `needs_documentation`
  gate on (`require-documentation`, Director-only).
- `documentation-no-change` — documentation → the next review, with a required `--reason`;
  the candidate stays exactly as submitted
- `documentation-sign-off` — documentation → the next review, with `--commit`: a
  documentation commit whose sole parent is the submitted candidate, published at the
  ticket's documentation ref. It becomes the ticket's candidate and clears every later
  sign-off; the board records both SHAs and the ref
- `documentation-kick-back` — documentation → in_progress, with concrete findings
- The Librarian holds nothing else: no routing, publication beyond its documentation ref,
  merge or acceptance. See `switchyard-librarian-guide.md`.

**Research role** (a Researcher, or the implementer the project named; only where the
project runs the research stage)
- A ticket enters `research` only by the Director's `start-research`, after its brief —
  the question, a timebox and what a usable answer looks like — is written.
- `submit-finding` — research → research_review (or → analysis without Audit), with
  `--commit`: a findings commit that adds or edits only the ticket's own file under the
  research directory (`docs/research/<ID>.md` by default)
- `submit-finding-without-commit` — the same move, for a finding with nothing to keep; the
  required `--reason` is the finding
- `research-hand-back` — research → analysis, when the question cannot be researched as
  written
- A Researcher holds nothing else: no routing, implementation, follow-up tickets or
  publication beyond its findings ref. See `switchyard-researcher-guide.md`.

**Plan owner** (the designer, or the implementer `switchyard plan-gate` named; only where
the project runs the plan gate)
- Works plan tickets in Implementation with the implementer moves above. A plan ticket's
  candidate changes the plan file and, where a ruling belongs on record, the decision log,
  and nothing else, and its plan holds one valid `plan-index` block; the board refuses the
  submission otherwise.
- When every ticket of a milestone's deliverables is Done or cancelled, the board tells the
  plan owner and the Director once that a re-plan is due. See `switchyard-plan-guide.md`.

**Publisher** (a system actor with no pane, model or session; only where the project runs it)
- The `publication` stage follows Audit: every approval out of Audit enters it. The
  board's listener publishes the exact approved candidate to the integration branch, as
  a compare-and-swap fast-forward on the public tip. A candidate the Librarian
  signed off with a documentation commit is published as the board recorded it: the
  implementer's commit with the Librarian's documentation commit on it (two, after a
  correction that followed Audit's documentation-only return), in one push, each commit
  with its own author. No squash or resubmission is needed for it.
- When main moved on since, the Publisher puts the approved commit (or the whole recorded pair)
  on the new main itself, if its parent was a tip of main, main changed none of its files, the
  two do not both touch migrations, it applies without a conflict and its patch-id stays the
  same. Author, message, trailers and every sign-off stay. The ticket's commit becomes the
  published one, and the comment names both, the patch-id and the main it was moved onto.
  Your branch and worktree are left as they are (SYRD-1137). So do not rebase a submitted
  candidate just because main moved. Then:
  - `publication_published` — on to where Audit used to approve into (User Review or Final
    Sign-Off by the usual gates), with evidence in a comment;
  - `publication_return` — back to the implementer when the candidate must change (main
    advanced and the change cannot be moved as it is, more than one commit other than that
    recorded documentation layer, a merge, history differs, published nowhere, main already
    holds everything it changes though no commit there is the same change), every sign-off
    cleared, with the exact diagnostic. Rebase onto the new main and resubmit;
  - `publication_escalate` — to `publication_failed`, the Director's, for anything else,
    including a main the Publisher did not move (`provenance`).
- Where the project also runs the research stage, a finding the Director accepts with
  `publish-finding` enters the same stage from triage, and the Publisher has two moves
  of its own for it: `finding_published` — on to Done, with no Final Sign-Off — and
  `finding_publication_return` — back to the research role, for example when main
  changed the finding's file since. An escalated finding goes to `publication_failed` like any other ticket.
- Nobody else can take those moves. You never publish main yourself.
  `switchyard-publish-candidate` publishes your candidate ref and nothing else. It refuses
  a ref that is the branch the remote's HEAD names, a symbolic ref, or the target of one,
  and a commit already on that branch. Its push runs no hook of your worktree's. If the
  branch moved onto your commit while it ran, it fails: do not submit, tell the Director.
- A commit the board's copy doesn't have yet (pushed some other way) isn't fetched by the
  board itself. It asks your project's listener, which refreshes the copy as the project
  account, and waits up to 8 seconds. If the listener doesn't bring it in, the submission is
  refused as `unknown commit_hash`, naming `switchyard-publish-candidate`. Publish with that
  and submit again.

**Director**
- `route` — the general move, from almost anywhere to almost anywhere. Director-only.
- `reassign` — a new owner in the same stage, with `--assignee` and a required `--reason`.
  Changes no stage, no gate and no sign-off. Serial focus still applies: an implementer who
  already holds work gets the ticket in their queue, not handed to them.
- `defer` — → backlog
- `cancel` — → cancelled
- `mark-done` — director_review → done (with `--commit-hash`)
- `research-brief` / `start-research` — where the project runs the research stage: write
  a ticket's brief (also `create-ticket --research`), then analysis → research. The research
  role keeps its conversation between research tickets; `--new-topic` clears it first.
  `return-finding` sends a finding back to the research role; `close-on-finding` closes the
  ticket as Done on it. Where the project also runs the Publisher, a finding with a
  commit is accepted with `publish-finding` instead: the Publisher publishes the findings
  commit to main, and the ticket is Done. A stale finding goes back to the research role.
  `finding-publication-kick-back` returns a finding whose publication failed. A research
  ticket never enters User Review.
- `set-deliverable` / `request-scope-change` / `plan-ticket` — where the project runs the
  plan gate: name the deliverable a ticket serves, or that it is unplanned and why (also
  `create-ticket --deliverable` or `--unplanned-reason-file`); open or extend a plan ticket
  for work the plan does not cover, with the waiting ticket blocked on it; mark a plan
  ticket (also `create-ticket --plan`). The Director never edits the plan. See the Director
  guide's **Scoping from a plan**.
- `director-dat-sign-off` / `director-dat-kick-back`
- `publication_retry` / `publication_kick_back` — from `publication_failed`: back to the
  Publisher, or to the implementer with every sign-off cleared (`workflow-action`). A
  finding's way back is `finding-publication-kick-back`; `publication_kick_back` is
  refused for it.
- `set-blockers`, `release-external-blocker`, `set-manually-controlled`, `edit-fields`
- `release-draft` — draft → analysis
- `force-move` / `override-move` — last resort; **always narrate in a comment**

**Non-user roles**
- `request-dependency <id> --role <role> --reason-file PATH` — the action to use when your
  work is waiting on somebody. It records the reason as a comment AND sets the durable
  wait in one transaction, so the board cannot believe the work is yours and moving while
  you wait (SYRD-133). Prefer it over bare `await-role`: same wait, plus the sentence the
  awaited role needs in order to act. It does not reassign; the work is still yours.
  A comment the awaited role makes after it was told answers it (SYRD-1276): its reminders
  stop and the ticket's owner (the Director in a stage of the Director's or the User's, and where the awaited role is the owner itself) is told once, to read its comments from the time of its first one on, and then act or `clear-awaiting-role`; a Director that waits on itself is told nothing. A
  Librarian's ends the wait; after any other, escalation is 30 minutes from its last comment. On a ticket queued behind its implementer's active one, an answer meant for that owner is held: the owner is told once, when the ticket takes up the slot, a Librarian's answer ends the wait only then, and the escalation counts 30 minutes from then.
- `set-blocked-reason <id> --blocked-reason-file PATH` (or `--clear`) — implementers: keep
  the ticket's blocker explanation current while you own it in an implementation stage,
  as you find, refine or resolve the reason, instead of leaving the Director to rewrite
  it (SYRD-723). It changes that text and nothing else: no blocker, state, assignee or
  wait. Saving text records no wait, clearing it ends none, and it never stands in for
  `request-dependency` or for the stage's declared transition. While a blocker stands,
  its explanation can be revised but not emptied. It works only from your own registered
  pane, over the board's socket, and the board refuses it on another owner's ticket,
  once the ticket has left implementation, and from a replaced or retired runtime. Each
  change is recorded in the ticket's field audit under your role and runtime.
- `request-blocker-review <id> --ref operator:<name> --reason-file PATH` — implementers: when
  the Director kept a standing external blocker while you finished work it waited on, and
  that work is done and recorded, tell the Director it is ready for review (SYRD-726).
  `request-dependency` is refused while the blocker stands, and a plain comment reaches no
  one. The Director gets one notice with the blocker and your reason, and you get none. The
  request releases nothing and changes no blocker, stage, assignee or sign-off; only the
  Director releases, keeps or replaces it, and the release tells you once, with the result.
  The same request again changes nothing. A different one is refused until the Director has
  answered with a comment, the release, or the blockers recorded again. A notice for a
  blocker released before it was delivered is dropped. It works only from your own
  registered pane, over the board's socket, on a ticket you own in an implementation stage.
- External blockers (director) — `set-blockers <id> --blocked-by syrd:SYRD-269 --blocked-reason-file PATH`
  records a wait on another board's work (SYRD-270); `--blocked-by operator:<name>` records a
  wait on a person whose step has no ticket (SYRD-273). It never resolves by itself, whatever
  the other board does; while it stands the ticket keeps its stage and owner, its
  reminders and handoffs are silent, and submission is refused. While an `operator:<name>`
  blocker stands, a User comment on the ticket notifies the Director once instead of the
  owner (SYRD-725); the comment releases nothing. End it with
  `release-external-blocker <id> --ref syrd:SYRD-269 --reason-file PATH`, adding `--commit <sha>`
  when the wait was for a commit this board could not see: the release is then refused
  until this board's own repository resolves it. The release moves nothing. A
  `blocked_reason` with an empty `blocked_by` is a note, not a wait: it suppresses no
  reminder, and `set-blockers` refuses it (SYRD-285).
- Clearing (director) — `set-blockers <id> --clear`, given alone, removes every blocker and the
  reason (SYRD-1171). It is refused while an external or operator blocker stands; that one ends
  only with `release-external-blocker`.
- The User is never a dependency (SYRD-662). `request-dependency`, `await-role` and every
  other write refuse to name the User, and say what to do instead: finish the stage through
  its declared transition, with the UAT steps on the ticket, so it reaches User Review after
  every gate it owes. Entering User Review itself needs every sign-off the ticket owes, the
  Director's override included. The one wait on the User is the Director's
  `await-user <id> --reason-file PATH --request-file PATH`, in a stage the workflow lists in its
  optional `user_waits`; the request shows on the ticket's card. A wait on the User the board
  does not admit is reported on the ticket (`user_wait`), put in the Director's queue, and
  repaired the ordinary way: `clear-awaiting-role`, or the owner finishes the stage.
- `await-role` / `clear-awaiting-role` — mark or clear an active ticket as waiting on a
  role. Use it when the next action is genuinely someone else's and there is no ticket to
  point `blocked_by` at (that field takes this board's ticket IDs, or another board's as
  `project:PREFIX-N` — see external blockers below). It does **two** things:
  the ticket's nudges are suppressed for four hours, and — for `director` only — the
  ticket appears in `ticket-board-read director`. Both matter: before PGU-906 only the
  suppression worked, so escalating made a ticket silent *and* invisible. Note the
  asymmetry, because it is a real limit and not an oversight in your reading: the
  per-role queues (`ticket-board-read queue <role>`) filter on assignee alone, so
  `await-role` at any role other than `director` still only mutes nudges.
  It does not move or reassign the ticket: the ticket stays in its own stage with its own
  assignee, which is what you want, because the work is still theirs.
  Do not `await-role` your own role: the normal write path rejects it, and a direct
  same-actor marker would be self-defeating because the same ticket-activity rule clears it.
  The marker clears when the awaited role ACTS -- a state change or a reassignment -- and
  not when they comment (a Librarian's excepted, above). "Seen, still blocked" leaves it
  standing: before PGU-909 that cleared it and the ticket dropped out of the queue while
  still blocked. If your reply IS what was awaited, clear it with `clear-awaiting-role`.

**User (the human)**
- `user-sign-off` — UAT user_review → director_review
- `user-reopen` — back to analysis, from user_review, director_review or done
- `release-draft` — draft → analysis

---

## Test evidence: reuse what is exact, rerun for a reason

Running the same large suite again at every review stage multiplies latency and
adds no confidence when nothing it depends on has changed. Independent review means
independent judgment, not a duplicate computation. Each role's default:

**The implementer runs the suites the ticket touches and records them
exactly**, on the ticket, so that a later role can tell whether the result still
applies. Use the project's own picker where it has one (the hand-off names it; in Switchyard's checkout,
`python3 tests/sweep.py --affected --against HEAD^`, which takes the suites that
name what changed and the guards, and leaves those that only open it to the next
batch); only without one, choose by
hand: the suites you changed, those that name or import a changed file, the direct
callers' suites and the guards that scan the whole tree. Where the project tests in
batches (the hand-off says so, or a notice when the Director changes it while you hold the ticket), no ticket runs the whole suite, unless the Director
asked for `full` on it (below): main is tested whole once per batch of tickets, by the
project's own program where it declares one, else by the Director
(`switchyard-director-guide.md`, "Testing in batches"). Record:
- the candidate commit and its tree (`git rev-parse <commit>^{tree}`), and the base it
  was built on and tested against;
- the commands that ran, or the suite manifest, precise enough to repeat;
- the environment the result depends on: tool and runtime versions, database and
  schema, sandbox or disposable HOME;
- the outcomes, and for every suite that is red, a comparison of where it fails on the
  base and on the candidate.

**A ticket's test tier, when the Director set one.** Where a project's tests have tiers,
the Director says per ticket which one it needs: `partial` or `full`, with an optional
reason. It is under Flags in `ticket-board-read ticket <id>` (`test_tier`,
`test_tier_reason` in `--json`) and in the hand-off notice. The implementer runs at least
that tier and records which one ran. Audit checks that the recorded run covers the tier
(a run short of it is incomplete evidence, a reason to rerun below) and its sign-off says
what it ran and what it reused. The board records the instruction and enforces nothing,
and only the Director sets or changes it. The tier also sets how wide a reviewer's own
mutation run may go: `partial`, or no tier, keeps it to what the ticket changed (the
mutation rule below); `full` lets the reviewer run the wider plan.

**Audit verifies that this evidence is about this candidate, then reviews the work.**
- Provenance and applicability: the recorded commit and tree are the ticket's
  candidate, the base is the one the candidate sits on, the run was complete, bounded
  and finished, and red suites were compared with the base.
- Read the affected code and tests.
- Run independent, focused checks chosen from the risk you see: add or rerun the
  tests that answer a concrete review question, kill a mutant of your own, probe the
  boundary the change touches.
- Code the served board or listener loads: run the release smoke on the candidate
  before you sign (`git archive <candidate> scripts examples | tar -x -C <dir>`, then
  `python3 -I -B scripts/release_smoke.py --release <dir> --project <any name>`).
  Repository-root suites import `scripts.ticket_board` and are not evidence for it.
  NOT READY is a kick-back.
- A ticket that changes installation, upgrades, project provisioning or a database
  migration, or a risk you name that only an installed host would show: also install the
  candidate in a disposable VM and use it as production does. For other served code the
  release smoke is enough, since main is installed in a VM once per batch of tickets. The
  command is `tests/vm_kit/vm_kit.py check --commit <candidate> --keep-logs <dir>`, from a
  checkout that holds the candidate. That is the real `./install`, a tenant from `switchyard new`,
  the real board and listener, a dry run from the Director's pane and a listener
  delivery. Run each further affected `--dry-run` in a VM of your own and record the
  output ([the review VM](../syrd-857-test-vm.md)). A failure is a kick-back.
- Do not rerun the complete suite merely because the ticket entered Audit.

**The Director's Final Sign-Off** verifies the exact audited or published candidate,
the review decisions, any unresolved findings, the size, provenance and publication
gates, and the acceptance evidence, and runs the release smoke when served code
changed. It runs no full sweep, and a VM install only for a change to installation,
upgrades, project provisioning or a database migration (`switchyard-director-guide.md`,
"Reviewing: verify, do not trust" and "Testing in batches").

**A complete rerun at Audit or Final Sign-Off needs a concrete reason, recorded
first.** Before you start one on an unchanged candidate, post a short comment on the
ticket naming what could make the result differ. Valid reasons:
- the candidate commit or tree, or the tested base, differs from the evidence,
  including a non-mechanical rebase, a merge, or a documentation commit that can
  affect tested behaviour;
- relevant dependencies, toolchain, database or schema, generated artifacts,
  permissions, platform or runtime configuration changed;
- the recorded run was incomplete, unbounded, interrupted or ambiguous, lacks exact
  commands or results, or cannot be tied to the candidate;
- baseline and candidate failures were not compared adequately;
- review found an untested risk, a mutation survivor, a security boundary, suspected
  flakiness or nondeterminism, or a contradiction in the submitted evidence;
- a required release, host or live acceptance property cannot be established from the
  existing evidence;
- the project's own policy, or the ticket, requires the run.

Not a reason by itself:
- the ticket entered a new stage;
- another role wanting its own copy of an exact, applicable result;
- elapsed time, while the candidate, base and relevant environment are unchanged;
- generic caution that names nothing that could make the result different.

When the reason concerns one area, rerun the suites for that area, not everything.

| Situation | What the reviewer does |
|---|---|
| **Unchanged candidate**: the ticket's commit and tree, the base and the environment match the evidence | Reuse the run. Verify its provenance, read the change, run focused checks. No complete rerun. |
| **Moved by the Publisher** onto a newer main: the ticket names the approved and the published commit, with one patch-id | Nothing. The approval stands, and Audit is not asked again. |
| **Mechanical rebase** by the implementer, onto a main that moved: the range-diff shows the patch unchanged, and main's new commits share no files or behaviour with it | Say why it is mechanical. Reuse the run for the change, and rerun the suites that cover both the change and what main added. |
| **Non-mechanical rebase or merge**: conflicts were resolved, or main changed code the change calls | A valid reason: the tested tree differs. Rerun the affected suites, and choose more widely when the overlap is broad. |
| **Librarian documentation commit** on top of the candidate | Read its diff; the decision comment lists every path. Prose that nothing executes changes no test result, so reuse. If it touches anything a test or program reads (embedded help, executable examples, configuration, a document a test pins), rerun the suites that read those files. |
| **Migration or runtime change** between the run and now: a new migration on main, another database version, a changed dependency or permission | A valid reason: the environment the result depends on changed. Rerun the suites that exercise it. |
| **Flaky test**: a test failed once and passed on retry, or results differ between runs | A valid reason, for that test: rerun it enough times to tell flaky from broken, and record the counts. A complete rerun answers nothing more. |
| **Baseline-equivalent failures**: suites red on both base and candidate, with matching failure points recorded | Reuse. The comparison is the evidence. Failure points that were not compared are a valid reason to rerun those suites on both sides. |
| **Security finding**: a trust boundary, permission or secret path the evidence does not exercise | A valid reason: an untested risk. Add or run the test that exercises that boundary, and kick back if it is missing. |

**Mutation testing: mutate what the ticket changed.** A reviewer's mutants are focused
checks like any other, so they are scoped the same way:
- **Mutants go on the change.** Put them on the lines and behaviours the candidate adds
  or changes, chosen from the risk you see. Run them against the tests covering that
  area: the ticket's own suites and the suites that exercise the changed modules. Never
  run them against the whole corpus.
- **A few semantic mutants beat hundreds of syntactic ones.** On an ordinary ticket, a
  reviewer's own mutation work is a handful of mutants that each answer a review
  question. Reuse the implementer's recorded mutants rather than regenerating them; your
  own are the ones nobody tried.
- **Scope, not time.** The rule is about what the mutants target, not how long the run
  takes: a long run is fine when the scoped area needs it. It is bounded like any run
  (`switchyard-bounded`, with `--expect` for one that legitimately runs long), which stops
  a mutant that never ends, not a long but legitimate run. A mutation plan declares a
  budget scaled to it: `switchyard-bounded --mutants N --clean DUR -- <driver>`, each
  mutant up to ten times the measured clean run, as one case is bounded. `tests/sweep.py`
  declares its own budget from its suites, `--jobs` and `--timeout`. Neither pages the
  Director unless it outlives that budget.
- **A whole-corpus run is the exception:** the ticket's test tier is `full`, the project
  asks for one, or it is a milestone-boundary test-integrity pass
  (`adversarial-collaborative-methodology.md`, "Coverage chasing").
- **A survivor is still a finding**, whatever the run's size.

This is not trusting conclusions. Read the source, act on any failing or
contradictory evidence, and verify focused claims yourself. A bare "tests pass" with
no commit, commands or output is a claim, not evidence. Say in your sign-off what you
ran yourself and what you reused, naming the commit and tree the reused evidence
covers. Nothing here changes a board authority, a transition, a gate or a test
requirement: a run the project or the ticket requires is still owed.

---

## The board skill

Every pane also has a `switchyard-board` skill installed in whichever CLI it runs,
covering the same tool usage and safety rules in the compact form an agent loads
while working. Directors have a second one, `switchyard-director`, overlaying it
with the controls only they may use; other roles are not pointed at it, and the
board refuses those operations from anyone else regardless of what a session has
read. It is a projection of one source, so it says the same thing on every
supported runtime. Load it when you are about to touch the board; read this guide when
you need the mechanics behind it. If a session reports it cannot find the skill,
`switchyard board-skill verify` says which runtime is missing it and
`switchyard board-skill install` restores it.

---

## Reading the board

**Read with HTTP GET. Never add a comment to "have a look".** Comments notify the
assignee.

**You do not need to look the address up.** Every pane is launched with it in the
environment, so use the variable rather than a hardcoded port:

```bash
curl -s "$TICKET_BOARD_URL/api/board"            # whole board + columns
curl -s "$TICKET_BOARD_URL/api/tickets/PGU-123"  # one ticket, with comments
echo "$TICKET_BOARD_URL"                         # if you want to see it
```

`TICKET_BOARD_SOCKET` is set the same way for the write path, and the write client uses
both by default. Each project gets its own port, socket, database and service unit, all
derived from the project slug — so a pane cannot reach another project's board by accident:
it does not have the address.

---

## Writing to the board

Two equivalent paths. Both enforce the same rules.

**Shell, from the role's pane:**

```bash
ticket-board-write submit-to-audit PGU-123 --commit-hash abc1234
ticket-board-write audit-sign-off PGU-123 --problems 0 --review-effort normal --text-file PATH
```

The pane supplies `TICKET_BOARD_CALLER_ROLE`; do not replace it with another
role. `--caller-role` only makes the identity you already hold explicit. It is
not a way to act for somebody else.

Subcommands are the operation name with dashes: `submit-to-audit`, `audit-sign-off`,
`mark-done`, `set-blockers`.

### Reporting Switchyard issues upstream

`file-report` creates a ticket on **another project's board**. Use it only for a
Switchyard platform defect, suspected or confirmed, or for a deliberate escalation to that
project. Work for your own project goes on your own board with `create-ticket`, every time: no
local create, comment, transition or dependency request ever reaches the upstream board.

The filing role confirms each report itself, with the digest from its own preview, and does not ask
the User first. Report a suspected platform defect as soon as you have the
evidence, and mark what is only suspected. Keep anything private, any secret, and anything
that belongs on your own board out of the report.

Every report takes two steps (SYRD-602).

**1. Preview.** The command alone writes nothing anywhere:

```bash
ticket-board-write file-report \
  --title-file title.txt \
  --body-file report.md \
  --external-source-ref "$TICKET_BOARD_PROJECT:local-context"
```

It prints:
- both projects, and your caller role;
- the destination's ticket prefix;
- the title, the requested state, the source reference and attachments;
- a summary of the body;
- a digest.

Read it. If it is neither a suspected or confirmed platform defect nor a deliberate
escalation, stop: nothing was filed.

**2. Submit exactly that report.** Run the same command again, adding
`--submit-upstream --expect <digest>`.

- **Changes are refused.** If the title, body, requested state, source reference, origin or
  destination changed since the preview, the digest no longer matches. Both this command
  and the upstream board refuse it. Preview again.
- **Replays are harmless.** Submitting the same confirmed report twice returns the ticket
  it already created.
- **No standing permission.** Nothing replaces the per-report digest: not a configured URL,
  not a token, not a flag. Ancestry or configuration is not consent, and it is not a reason
  to ask the User first either: the filing role confirms the digest itself.

**Things that stop at the preview:**
- an upstream that is missing or unreachable;
- a report board that is your own project's board.

#### Following up on your own report

A report your project filed can be followed up afterwards (SYRD-677): a comment, a
correction, a request to withdraw it, or a note that a later finding supersedes it. A
follow-up is added to that report as a comment attributed `reporter:<your project>`, and
the upstream Director is told once. It changes nothing else on the ticket: a withdrawal or
a supersession is a request for the upstream Director to act on, not a change.

It takes the same two steps:

```bash
ticket-board-write report-follow-up --ticket SYRD-673 --kind supersession \
  --text-file note.md
# then the same command with --submit-upstream --expect <digest>
```

- **Kinds:** `comment` (the default), `correction`, `withdrawal_request`, `supersession`.
  The text is up to 8000 characters; `--text-file -` reads it from standard input.
- **Only your own reports.** Your project is read from your report credential, never from
  an argument. A ticket that was not filed as a report, or was filed from another project,
  is refused. So is a report whose source reference changed since the preview.
- **Exactly once.** The digest binds the board, the ticket, your project, the report's
  source reference, the kind and the literal text. The same confirmed follow-up sent again
  adds nothing.
- **Any state.** A follow-up is accepted on a report in any state, a finished one included,
  so a correction is always possible.
- **It needs the credential bound to your project.** The board's shared report token, which
  credentials held before SYRD-677, files reports but cannot follow one up. The next upgrade,
  or `sudo switchyard upgrade <project> --only upstream-report`, replaces it.
- **When it ends, your Director is told** (SYRD-827). With the same bound credential, your
  board's listener reads `GET /api/report-status` on each ancestor: your project's ended reports
  there, and whether your release contains each closing commit. Each close gives your Director one
  notice, except a Done close on a commit neither your release nor the release installed on the
  host contains yet (SYRD-868): that one is recorded silently, and the next install's release
  notice, which carries the fix, names the report instead. Until a notice that names the report
  reaches your board, or your release carries the fix, the close stays pending (SYRD-869,
  SYRD-870): if the installed release comes to carry it and no notice named it, it is told then,
  once. One the installed release already
  contains is told, with that release: its install's notice went out before the close. A
  close no release will follow carries its reason: a cancel, its Director's latest comment; a Done
  close with no commit, the reason its no-code submission recorded (kept by the board when the move
  is made), or else its Director's latest comment. The read changes nothing upstream, and the
  shared token cannot use it.

#### More than one upstream board: report ancestry

A project has at most one **report parent**, and a parent may have its own (SYRD-721).
MEFP uses SAPI as a library: a defect in MEFP's use of SAPI may be SAPI's to fix, and
Switchyard's too where it touches orchestration or reporting. With MEFP → SAPI →
Switchyard, MEFP's **report ancestors** are SAPI, then Switchyard, nearest first. Ancestry
is about where reports go. It is not a ticket's parent or children, and not a code
dependency.

```bash
ticket-board-read report-ancestors          # --json for a program
```

It lists the immediate parent and every ancestor, nearest first. Each entry shows:
- the project's name, slug and ticket prefix;
- whether its board answered as that project;
- whether this project holds a usable report credential for it.

It never shows a URL or a token.

The board page shows the same ancestors under **Reports go to**. A healthy parent shows only
its name and ticket prefix, with an arrow between several. A fault is named after the name in
a few words: **not verified**, **unreachable** or **no credential issued**; the tooltip holds
the detail. A chain that stops early adds `(stops: …)`.

The board service cannot read your project's files, so its credential answer is root's
records only: whether a credential was **issued** for each ancestor (in
`GET /api/report-ancestry`, `credential.issued`, never `usable`). Only
`report-ancestors`, run in your pane, checks that the credential file is there, readable,
and bound to your project. If the two views differ, rerun the narrow step below: it
rewrites a missing or changed credential file, or repairs root's missing issuance record
without rotating a current private credential. This is deliberate least privilege: the
board service never reads report tokens, and no role's report of what it saw is shown as
proof.

**One target, normally.** `file-report` without `--to` files to the immediate parent,
exactly as before. Name one ancestor with `--to <project>`: its slug, its name or its
ticket prefix. Use `--to all` only when the *same* report genuinely concerns each
ancestor, for example a library defect that is also a platform defect. Having ancestors
is not a reason to file more than once. Nothing fans out unless you say `--to all`.

```bash
ticket-board-write file-report --to all --title-file title.txt --body-file report.md --external-source-ref mefp:MEFP-12
# preview: "Destination: All ancestors (Stellaris API, Switchyard). This would create 2 NEW tickets ..."
# then the same command with --submit-upstream --expect <digest>
```

**The two steps cover the whole set.**
- **Preview.** It names every destination and says how many tickets will be created.
  It writes nothing.
- **Submit.** `--submit-upstream --expect <digest>` files exactly that report to exactly
  those boards. The one digest binds every destination, and each board still checks its
  own confirmation.
- **Refused before anything is written:**
  - a target that is not one of your ancestors, or a name that matches two of them;
  - a board that does not answer as the project root recorded;
  - a missing credential, or one bound to another project;
  - a broken chain, such as a cycle.
- **Each destination gets its own ticket.** It carries your origin project and source
  reference, plus the shared **report group** (`rg-…`), which the board says on the
  ticket. Related reports can be recognised, and neither board controls the other.

**A partial result is said exactly, and is safe to retry.** Boards are written one after
another, not in one transaction. If one takes the report and another fails, the command
names each outcome (created, already there, or FAILED and why) and exits non-zero. Run the
same command with the same `--expect` again:
- it files only where the report is missing;
- a board that already took it answers with the ticket it created, even when your own
  record of it is lost.

Your project keeps a receipt per destination, owner-only, in
`~/.local/state/switchyard/<project>/report-receipts/<group>.json`. A receipt names the
ticket, the board and the credential file it used, never a token.

**Following up one ticket or all of them.**
- `report-follow-up --group <rg> --to all` follows up every ticket that report group
  filed.
- `--group <rg> --to <project>` follows up just that board's ticket.
- `--to <project> --ticket <ID>` names one ancestor's ticket directly.

Each takes the same preview, one confirmation and safe partial retry. A follow-up to a
board that already took it adds nothing.

**Choosing or changing a project's report parent is root's**, through one narrow step, described in
"Connecting a project and choosing its report parent" below.

**No one-step path exists, for anyone.** No automated reporter exists. A health or crash
monitor that needs to report upstream must first be given its own declared, authorised
path on the receiving board, one an ordinary tenant credential cannot claim.

#### Connecting a project and choosing its report parent (operators)

Two things make a project able to report, and they are kept apart.
- **Root's record of its report parent.** This is `report_parent` in the project's
  root-owned registry record, with every change in `report_parent_history` (from, to,
  when, who). The ancestors after it are read from the same records. The board API
  cannot change it, and neither can the project's own configuration.
- **The link its panes carry.** Each pane's environment has:
  - `TICKET_BOARD_REPORT_URL`: the immediate parent's board;
  - `TICKET_BOARD_REPORT_ORIGIN_PROJECT`;
  - `TICKET_BOARD_TENANT_REPORT_TOKEN_FILE`: the path to the immediate parent's 0600
    credential, by default `~/.config/<project>/upstream-report.env`.

  These come from `upstream_report_url` and `upstream_report_token_file` in the
  project's configuration. A token is never put in the configuration, which every role
  can read, or on a command line.

  Each other ancestor's credential sits beside it in
  `~/.config/<project>/report-credentials/<ancestor>.env`, also owner-only, and found
  from that path. One board's token is never used at another.

**One narrow step sets both, and runs no other upgrade phase.** It touches no release,
ownership, workflow, identity or pane (SYRD-548). Name the parent by its registered
project slug:

```bash
sudo switchyard upgrade mefp --only upstream-report --upstream-report-board sapi --dry-run
sudo switchyard upgrade mefp --only upstream-report --upstream-report-board sapi
sudo switchyard upgrade mefp --only upstream-report          # the parent already recorded, or the host's declared board
sudo switchyard upgrade mefp --only upstream-report --no-upstream-report   # no parent
```

**What the step does, in order:**
1. It checks the parent and the whole chain it brings, and refuses, writing nothing, on:
   - a project that would be its own parent, or a cycle;
   - an unregistered project;
   - two links with the same board or ticket prefix;
   - any board that does not answer as the project root recorded.

   Nothing is inferred from other boards on the host or from repository remotes.
2. It writes the link and the immediate parent's credential.
3. It records the parent with a history entry.
4. It issues one report-only credential for each ancestor's board.

After a complete run, running it again changes nothing. After a partial local failure, a
retry completes the missing credential file or root issuance record without rotating a
current private credential. Removing or changing a parent erases nothing: credentials
already issued and the project's receipts stay, so a report filed before the change can
still be followed up. When the step writes a new link while panes are running, it names
the panes that need a relaunch; each pane carries the link from its next launch. A full
`switchyard upgrade` with `--upstream-report-url` still records a link as part of an
upgrade, but no project needs one for this.

**Where a new project reports.** `switchyard new` decides before creating anything,
and the board it connects becomes the project's report parent.
- **The default is root's declaration.** Every board mints a report token, so which
  board takes this host's tenant reports is declared once, in that board's root-owned
  registry record:

  ```bash
  sudo switchyard upgrade syrd --only accept-reports     # --only refuse-reports withdraws it
  ```

  With exactly one board declared, `switchyard new` connects every new tenant to it
  before any pane starts, and says so before its confirmation and again at the end.
- **The first board on a host is its receiver.** When `switchyard new` runs on a host
  with no board registered at all, the board it creates is declared the host's report
  receiver, once it answers, as `--only accept-reports` would declare it. It says so
  before its confirmation. Every later `switchyard new` on that host, by any user,
  connects to it with no other command. It is done once per host: a receiver declared
  in the meantime is never replaced, and running it again writes nothing.
  `--no-upstream-report` declares nothing. If the new board does not answer in time,
  `switchyard new` names the one command that finishes it, and `resume-provision` tries
  again.
- **No single declared board.** On a host that has boards but no single declared,
  working receiver, `switchyard new` asks which board takes the tenant's reports. It
  asks right after its root check, with its other questions, before the role questions
  and before creating anything (SYRD-778):
  - The choices are the declared boards that can take reports, by slug and name, and
    `none` (the tenant cannot file reports).
  - The default, shown in brackets, is the Switchyard project's own board (registered as
    `Switchyard`, `syrd` on the Switchyard host) when it is one of them. `--yes` takes
    that default.
  - With no Switchyard board among them there is no default: the question must be
    answered, and a `--yes` run is refused, naming the flag.
  - With no board declared, only `none` is offered, and the `--only accept-reports` the
    host lacks is named. That command names a board only when root's own registry
    records show this host's tenants connected to that one board.

  A run nobody can answer (no terminal and no `--yes`) is refused with the repair, as
  before. An undeclared board is never offered as a receiver (SYRD-686).
- **Choosing explicitly.** `--upstream-report-board <slug>` names the parent;
  `--no-upstream-report` creates the tenant unable to file, with a warning naming the
  repair.

A board that does not answer at its URL as itself is never recorded as connected. What
became of the connection (connected, failed, opted out, or no board available) is kept in
the tenant's registry record, and `switchyard status` shows it for every project. A
project connected before ancestry existed has that one board declared as its parent at
its next upgrade, so it reports exactly where it did.

**Credentials are refreshed on every upgrade, because they go stale silently.** A board
checks a report token against secrets minted when its own environment file was first
written. A cutover therefore mints new ones, and every credential handed out before stops
working. Nothing notices, because the thing that would notice is a tenant trying to report
that something is wrong. MEFP's copy was from 2026-08-31, and its Director could not file
at all (SYRD-238).

Each upgrade, and each `--only upstream-report`, resolves every board in the chain from
the host registry and writes each credential atomically, 0600 and owned by the tenant.
Only report credentials are ever read. Running it again writes nothing.

**Each credential is bound to the project** where that board reads bound credentials
(SYRD-677).
- **What it is.** It is derived from that board's own binding key
  (`TICKET_BOARD_REPORT_BINDING_KEY`, in its environment file). The key is never given to
  any tenant, and is not the report secret every tenant once held, so no tenant can make
  another project's credential.
- **What it allows.** It files reports from its own project only, and is the only
  credential that can follow a report up.
- **Older boards.** A board that does not read bound credentials is given its shared
  secret instead, and the next refresh asks again. A board provisioned before SYRD-677
  has no binding key. `sudo switchyard upgrade <board> --only accept-reports` gives it
  one, once; it takes effect when that board next starts, and each tenant's next upgrade
  then binds its credentials.

`file-report` in a pane with no report credential is refused with the narrow command,
never an upgrade.

An upstream report lands in `analysis`, assigned to `unassigned`, unless it asks for Backlog
and the board's Director allows that. `file-report --defer` asks for Backlog (deferred); the
request is the reporter's, written on the ticket by the board service either way, and it
is honoured only when the upstream board's Director has said so:

```bash
ticket-board-write set-report-intake --backlog-requests backlog --reason-file PATH
ticket-board-write set-report-intake --backlog-requests triage  --reason-file PATH
```

With no policy set, a deferred report lands in Triage with its request shown. `--defer` is
part of the report, so it is part of the digest: preview and submit with it. Only the
role holding the Director's `director_edit` capability may set the policy, and a report
may ask for Backlog and nothing else. Directors identify it
by the detail metadata: `Origin: <tenant>` and, when supplied,
`External Source: <tenant-local-ref>`. The report token can only create this report, and,
bound to a project, add follow-ups to that project's own reports; it cannot set `state`,
`assignee`, blockers, signoff flags, commit fields, or change any field of an existing
ticket. A follow-up shows on the ticket as `Reporter (<tenant>, external)`, not as one of
the board's roles.

**Python:**

```python
import os
import sys; sys.path.insert(0, "scripts")
from ticket_board.write_client import TicketBoardWriteClient
c = TicketBoardWriteClient(caller_role=os.environ["TICKET_BOARD_CALLER_ROLE"])
c.add_comment("PGU-123", text="...")
c.mark_done("PGU-123", commit_hash="abc1234")
```

### Writing free text safely

Every free-text option (`--text`, `--reason`, `--body`, `--blocked-reason`, `--note`, `--request` and the rest)
takes a file (`--reason-file PATH`) or standard input (`--reason -`). Use a **quoted heredoc** or a file. In
double quotes the shell runs backticks and `$(...)` before the board sees the text: Markdown backticks around a
command become that command running in your pane. Every role's pane has a pre-tool guard,
`ticket-board-shell-guard`, installed for Claude Code, Codex, agy, Copilot and Hermes. It refuses a shell call
that would let the shell evaluate a board command's text, before anything runs, and says how to resend it.
Single quotes break on an apostrophe. Write the reason into a file before using a `--reason-file PATH`
example, or pass it through a quoted heredoc:

```bash
ticket-board-write request-dependency PGU-123 --role ops --reason - <<'EOF'
The `--plan` default still reads $OLD_DEFAULT; "quotes" and backticks stay literal.
EOF
```

`"$(cat <<'EOF' ... EOF)"` is the same quoted heredoc, read through `cat`, and is accepted too:

```bash
ticket-board-write create-ticket --title-file title.txt --body "$(cat <<'EOF'
Body text with `backticks` and $variables, safely inert.
EOF
)"
```

---

## A ticket routed to the wrong implementer

A project may run an optional **Router**: a low-cost role that picks which
implementer owns work the Director has admitted to Implementation, or hands it
back to the Director's triage with a reason. Router can do nothing else, and it
holds no implementer slot, so any number of tickets can wait on it.

On such a project a new ticket goes straight to Router when you name no state
and no assignee: `create-ticket`, `file-bug` and another project's report alike.
`--draft`, `--state backlog`, `--state analysis` and `--assignee <owner>` keep
their meaning; with Router not running, or on a plan-gated board, the ticket
stays in triage and the board says why on it.

If Router (or anyone) gives you a ticket that belongs to another implementation
specialty, or that needs a Director decision first, do not proceed because the
error is rare. Use `implementer_kick_back` with a one-sentence reason:

```bash
ticket-board-write implementer-kick-back <id> --reason - <<'EOF'
This is app's renderer, not main's.
EOF
```

The ticket goes to Analysis for the Director, never straight back through
Router. You do not pick the next owner or change anything else. The board
records it as a Router misroute, which is how Router's model is evaluated: a
wrong assignment costs your interruption and the Director's correction.

---

## Talking to panes: directorctl

`directorctl` types into another pane's terminal. It is the delivery mechanism behind
notifications.

```
directorctl send [--user-asked] <tmux-target> <message...>   # send one line and submit
directorctl send-file [--user-asked] <tmux-target> <path>    # send a file's contents
directorctl submit [--user-asked] <tmux-target>     # submit what is already in the composer
directorctl capture <tmux-target> [lines]     # read a pane, read-only
directorctl callback <message...>             # message the director
directorctl status                            # which sessions exist
```

Targets look like `<project>-ops:0.0`.
While the project's work is paused, `send`, `send-file` and `submit` refuse to type into another role's pane (not the
Director's). `--user-asked`, straight after the command, sends anyway: only when the User asked for that message.
Before sending, `directorctl` exits tmux copy-mode in the target pane, so a
pane that was scrolled up still receives and submits the message.

**Rules that exist because they were learned the hard way:**

- **Prefer the board queue over a direct send.** Edit and route the ticket; the
  notification follows. A direct nudge yanks a pane mid-work and bypasses the record.
- **Never send into a busy pane.** Typing into a half-written message garbles both. Check
  pane state first; treat odd-looking input as possibly clobbered.
- **An empty prompt does not mean idle.** A working pane still shows its input line. Read
  the pane's content, don't poke it.
- **Never Ctrl-C a pane** unless you are certain it is stuck. You will destroy its context.
- **`capture` is read-only** and is the right way to see what a pane is doing, when you
  have a reason to look.
- **Capture one pane for a reason, never to watch.** Repeated captures, fleet-wide sweeps
  and status loops spend quota and duplicate what the board already reports. The board
  reports transitions, handoffs and stalls. The Director guide's **After routing, yield**
  lists the reasons that justify a capture, and how to bound one.

---

## Running commands from inside a pane

**Anything you run from a pane inherits that pane's identity.** The environment names a
pane target, and installed hooks write state to the pane the *environment* says you are —
not the pane you meant.

Before launching another agent CLI or a neutral probe from inside a pane, clear
the identity variables. Do **not** clear them for `ticket-board-read` or
`ticket-board-write`; those commands need the pane's real identity. Nor for
`switchyard restart-role` or `switchyard start`: each builds the launch's environment itself, without the
pane's identity or its agent CLI's own variables (SYRD-752).

```bash
env -u PGU_PANE_SESSION_ID -u TICKET_BOARD_PANE_SESSION_ID \
    -u PGU_TICKET_BOARD_PANE_SESSION_DIR -u PGU_TICKET_BOARD_PANE_STATE_DIR \
    -u TICKET_BOARD_PANE_SESSION_DIR -u TICKET_BOARD_PANE_STATE_DIR \
    -u TICKET_BOARD_PANE_TARGET -u PGU_PANE_TARGET -u TICKET_BOARD_CALLER_ROLE \
    <command>
```

That is the full set, and clearing a subset is the trap: leaving
`TICKET_BOARD_CALLER_ROLE` set means acting as the wrong role, which the board will
happily accept. The authoritative list is `PANE_TARGET_ENV_KEYS` in
`scripts/team_launcher.py` — check it rather than copying this block if the two disagree.

Overriding the state and session directories is **not** sufficient: installed hooks pass an
absolute `--state-dir`, so they will still write where the hook says. Clear the identity,
not the destination.

Getting this wrong writes one pane's state into another's record, and in the worst case
relaunches a role onto a session that is already in use.

### Recursive deletion always names a guarded target

Never write a recursive delete whose target comes from a variable without a guard:

```bash
rm -rf -- "${TARGET:?TARGET must be set}"
```

`${TARGET:?}` fails the command when the variable is unset **or empty**. Without it,
`rm -rf -- "$TARGET"` with an empty `TARGET` becomes a deletion with no operand, and
`rm -rf "$TARGET"/sub` becomes `/sub` — the filesystem root rather than your tree. Quote
the expansion too: unquoted, a target with a space becomes two targets.

This is not only about the damage. Claude stops and asks before a recursive removal whose
target is a critical path — `/`, `/etc`, a home directory, the working directory, or an
expansion that could become one — and **that confirmation is not skipped by bypass
permissions**. A role pane has nobody to press Enter, so an unguarded delete does not run
dangerously; it stops the role until somebody notices. Switchyard installs a hook that
answers that prompt for a pane already running in bypass mode, but the guard is what keeps
the question from being asked at all, and it is the only part that protects you when the
variable really is wrong.

The same shape applies to anything that walks a tree: `find "${ROOT:?}" -delete`,
`git clean -xdf -- "${DIR:?}"`, `rsync --delete` into `"${DEST:?}"`.

---

## Notifications

Notifications are delivered by typing into the assignee's pane. Two consequences:

- **Comments on terminal tickets (done/cancelled) do not notify anyone.** Write them for
  the record, not to reach someone.
- **Writing a ticket already triggers the notification.** Do not also send a message about
  it — you will deliver it twice.

### When work is paused

The Director (or the User) can pause all work in the project. `ticket-board-read pause` says whether it is, in which
mode, who set it, why and since when; the board page shows a banner.

- **Drain.** No new notice is typed into your pane while it stands. Finish the turn you are in, record it as usual,
  then stay idle. When you submit, sign off or kick back during a drain, the board's answer says work is paused:
  end your turn there and start nothing new. `ticket-board-read mine` and `queue` show the pause at the top. If the
  same turn is still running two minutes after you handed in (counted from the drain's start, for a hand-in shortly
  before it), the listener interrupts it with your CLI's own interrupt and keeps the conversation.
  Schedule nothing for yourself (`CronCreate`, `ScheduleWakeup`, `/loop`): in Claude Code, a
  scheduled prompt that fires during a drain is interrupted, and you are told nothing then. Board writes still work. The page's Drain button, and `ticket-board-read pause`, read **Draining**
  until every pane is idle and then **Drained**; your turn and your background commands are what they wait for.
- **Stop now.** Your running turn is interrupted on purpose with your CLI's own interrupt; the conversation is kept.
  You then get one notice, starting `WORK PAUSED`: write one comment on your ticket saying what is done, what is
  half-done and what is next, then start nothing new -- no command, ticket or transition. Background commands are
  left running and reported to the Director.
- **Resumed.** After either, if a turn of yours was interrupted or you hold a ticket you can work on, you get one
  notice starting `WORK RESUMED`: carry on from where you recorded you were.
  A turn interrupted after a hand-in during a drain is told at the resume to carry on with its queue.
  Notices that waited while paused arrive then, once each, if they are still current.

Only the Director and the User can pause or resume. The board refuses anyone else.

### A project marked complete

A project is marked complete by the User alone, from the board page ("Project completion…" in the ⋮ menu at the top right),
which then shows "Project complete" in its header; the board refuses every role, the Director included. The Director may reopen it (`ticket-board-write
reopen-project --reason-file PATH`). While it is not complete and no ticket is in an active stage -- every stage but
the backlog-like and terminal ones counts, held and blocked tickets too -- the Director is told once, after about a
minute, that no work is set up, and the User's phone 30 minutes later if still nothing is. `GET
/api/project-completion` reads the flag, who set it and why, and the counts.

---

## Things that surprise people

**Serial focus.** An implementer works one ticket at a time, but may have several assigned.
Route a second ticket to a busy implementer and it stays in Implementation, assigned, waiting
in their queue: no handoff, no highlight, no reminders, and it cannot be submitted. Commenting
on a waiting ticket does not hand it over either. When the active ticket finishes (or is
blocked, parked or reassigned), the next one becomes active and its owner is told, once.
Under the default policy that also happens when the active ticket reaches the User's review:
the implementer is free while the User reviews, and a User kick-back waits in their queue
behind whatever they took next. Once the role has been told of its active ticket (or started
receiving its hand-off), that ticket stays active even if a lower-numbered ticket comes free;
a ticket the role has not been told of yet gives way to an older ticket that comes free. Order
among waiting tickets is the lowest ticket number unless you set `blocked_by`; a blocked ticket
waits until its blockers resolve, and `parent_id` orders nothing. The ticket view and
`ticket-board-read ticket` show each ticket's place ("Queue: #2 in app's queue, behind
SYRD-601"). A board with a pull policy keeps work in its ready stage instead. This is the
design, not a failure (SYRD-568, SYRD-582, SYRD-1279).

**Who claims on a pull board.** On a pull board, every active, ephemeral implementer that owns
Implementation may claim, whatever the claim transition's actor list says. The board claims for
a worker, or names it as idle, only while its registered provider process is running. So
rotating workers means stopping some and starting others; the document is not edited. A
persistent (non-ephemeral) implementer is routed by the Director and never pulls. The board
never starts a worker, so claims never exceed the workers you run (SYRD-573).

**Rework waits for its author.** Rework returned to a busy author waits in the ready stage,
pinned to that author, and no other worker may claim it. If the author then holds nothing but
cannot take it (stopped, or its provider held for quota), the board records that at once. Once
it has lasted the policy's `idle_alert_seconds` while another worker sits idle, the Director is
told once: who the author is, why it cannot take the ticket, and who is idle. Nothing is moved.
Start the author to keep its conversation, or take the ticket out of the ready stage and route
it to an idle worker (SYRD-736).

**A package keeps its conversation.** On a pull board an ephemeral implementer normally starts
each new ticket in a cleared conversation. A ticket that shares a parent hierarchy (`parent_id`,
at any depth) with the ticket the same worker had just before continues that conversation
instead: no `/clear`, and its notice opens with one board line naming both tickets and the
shared ancestor. The board checks, once and durably, that:
- the earlier ticket passed the release gate (`scheduling.release_after`);
- nothing else was taken in between;
- no returned work is waiting to be restored;
- the pane is still in that ticket's session, from the same process, runtime and worktree.

Blockers, titles, branches and queue order never count. The decision and its reason are the
ticket's `context_continuation`. A check that cannot be completed starts fresh and tells you
once. To start a package's first ticket fresh anyway, before it is handed over, run
`ticket-board-write force-fresh-context <ticket> --reason-file PATH` (SYRD-626).

**A rework returns to the reviewer that kicked it back.** In a review stage with more than one
owner, a resubmission lands with the owner whose kick-back last sent it out, not the first owner,
and stays there, queued behind that reviewer's current review while it is busy. An owner named on
the submission is kept, and the Director's reassignment still wins. If that reviewer cannot take
it, the rework lands with the first owner as a first submission does, and the ticket says why in
one line. That happens when the reviewer:
- no longer owns the stage;
- is not registered, or its process is not running;
- is provider-held.

(SYRD-875)

**A review whose saved conversation cannot be restored starts fresh.** Under a pull policy, an
ephemeral reviewer that kicked a ticket back holds its saved conversation. If its runtime cannot
resume it (Codex, agy, Hermes), the rework returned to it is not parked:
- the old conversation is set aside;
- the pane is cleared at an idle boundary;
- the review of the exact candidate is handed over as a new one, once;
- the ticket records this.

A review that reaches such a reviewer any other way still parks: the reviewer is sent nothing, and
the Director is told once. The balancer never sends a review to such a reviewer, and never moves a
review the Director placed in the stage. The Director recovers a parked review in one of two ways:
- reassign it to another owner of the stage;
- run `force-fresh-context` on it: the reviewer's records of the old conversation are set aside, and
  the review of the exact candidate is handed over as a new one (SYRD-873).

**Blocked is not deferred.** If a ticket waits on another, set a blocker and leave it in
its owning stage. Moving it to backlog reads as abandoned.

**Deferred is not silently parked.** An *assigned* ticket sitting in backlog will be
nudged. Either unassign it, or set `manually_controlled` for a deliberate hold.

**`manually_controlled` mutes nudges and bypasses transition gates.** Use it only
for deliberate holds, never to force work through a gate. State changes still
normalize the assignee to the target stage owner, so a held ticket can submit to
audit without leaving an implementation-stage assignee in the audit stage.

**A `commit_hash` on a ticket is not proof the work is on main.** Always verify:

```bash
git merge-base --is-ancestor <commit> origin/main
```

Long-lived branches diverge. A branch cut days ago can revert everything merged since.
