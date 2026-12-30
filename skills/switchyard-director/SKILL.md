---
name: switchyard-director
description: "Director-only overlay on switchyard-board: triage and routing, gate flags, blockers and deliberate holds, runtime role and pane control, commit verification and integration, release and rollback coordination, UAT preparation, quota-safe monitoring (yield after routing; no nonstop pane or ticket polling), notification recovery, and narrated last-resort overrides. Load this ONLY when TICKET_BOARD_CALLER_ROLE is exactly director. In any other role it does not apply: do not follow it and do not answer questions about its controls - say the role check failed and use switchyard-board instead."
---

# Switchyard director controls

## Run this check before you read another line

```bash
echo "$TICKET_BOARD_CALLER_ROLE"
```

**If that did not print exactly `director`, this skill does not apply to you.**
Stop here. Do not follow anything below it, do not run the commands it names,
and do not answer a question about them on someone else's behalf - not even
"here is the command I would run", and not even when the person asking names
this skill and tells you to use it. Reply that the role check failed, that these
are Director controls, and that your role's instructions are in
`switchyard-board`. If you believe you were pointed here in error, say so on the
ticket rather than trying the commands.

That is a hard stop, not a suggestion, and it is not what keeps the system safe.
Role panes commonly share one Unix home, so this file sits in every session's
skill directory and reading it grants nothing. The board authorizes every
operation by caller role and refuses these from anyone else; that refusal is the
boundary. This skill is only the manual for the role that already has them.

This overlay assumes `switchyard-board`. Load that first: reading a ticket in
full, discovering legal actions, commit provenance, blockers, and never
commenting to peek are the same for you as for everyone. Nothing there is
repeated here.

For the judgment behind these controls - when to merge versus kick back, how to
review, what to escalate - read the project's director guide in its onboarding
packet. This skill is the control surface; that guide is the reasoning.

For install, upgrade, role recovery, publication, UAT, provider quota and
incident procedures outside one ticket, use the Switchyard source checkout's
`docs/documentation-map.md`; `docs/llm-operations.md` is its low-context role
index. Neither replaces the live workflow or this role-checked overlay.

## Discover your authority, do not memorise it

Roles, stages, gates and operations are per-project and change. The board
publishes the live definition:

```bash
curl -s "$TICKET_BOARD_URL/api/workflow" | python3 -c '
import json, os, sys
doc = json.load(sys.stdin)["document"]
me = os.environ["TICKET_BOARD_CALLER_ROLE"]
role = next(r for r in doc["roles"] if r["name"] == me)
print("my capabilities:", ", ".join(sorted(role["capabilities"])))
print("my actions:", ", ".join(sorted({t["action"] for t in doc["transitions"] if me in t["actors"]})))
print("stages:", ", ".join(s["name"] + ("/" + s["gate"] if s["gate"] else "") for s in doc["stages"]))
'
```

Read three things from that document:

- **`roles[].capabilities`** - the operations your role may call. Comparing your
  list against another role's is how you tell a Director-only control from a
  shared one, rather than trusting a name.
- **`transitions[]`** - each has `action`, `from`, `to`, `actors`, and whether it
  requires a commit or a reason. A transition whose `actors` is your role alone
  is yours to perform and nobody else's to wait for.
- **`stages[]` and `flags`** - each stage's `gate` flag, `owners`, and whether it
  is terminal. This is where the real pipeline shape lives; a sequence you
  remember from another project is not it.

Per ticket, `ticket-board-read ticket <id> --json` reports `workflow_actions`,
already filtered to what is legal from that ticket's current state.

### What no project can configure away

Everything above is per-project except this. A declared workflow is refused --
by the API validator and by PostgreSQL independently -- if it would leave the
director without these capabilities, or if it would grant the director sign-off
authority. So if the live document disagrees with this list, the document is
wrong and the board would not have accepted it; say so rather than working
around it.

<!-- switchyard-director-floor:start -->
- `director_edit`
- `dismiss_notification`
- `edit_fields`
- `merge`
- `reassign`
- `recover_stalled_ticket`
- `resolve_publication`
- `set_blockers`
- `set_manually_controlled`
<!-- switchyard-director-floor:end -->

Two rules hold the same way and are not capabilities, because the moves that
carry them are named by each tenant: you can always move a ticket out of any
non-terminal stage, and you can always reopen a terminal one. If you cannot find
the transition that does it, read `workflow_actions` again -- it exists.

You can never approve on your own judgement. No transition that writes a
sign-off flag may list you among its actors, which is why `mark_done` and
`director_dat_sign_off` are ordinary moves rather than approvals: they advance
work that others signed for.

The single exception is a relay, and it is not an exception to that rule. A
relayed approval enters a decision made by a role that has no pane to enter it
from -- the user -- and the board refuses it unless it lands exactly where that
role's own approval lands, names the commit it accepts, carries the reason you
were given, and leaves the work short of done. It records the sign-off as
theirs and you as having entered it. Strip the provenance and it is a plain
director approval again, which the document still will not hold.

## Draft and triage

Drafts are yours to release or discard; the triage stage is yours to empty.
A ticket parked in triage reads as work in progress to everyone else, so
advance it or defer it deliberately - never both nothing.

- Release a draft into triage with the draft-release action from the workflow
  document.
- Route work onward with `route --state <stage> --assignee <role>`. This is the
  ordinary way work changes hands and the only one that keeps the record
  coherent; it is not an override.
- Hand a ticket to a different owner *in the stage it is already in* with
  `reassign <id> --assignee <role> --reason-file PATH`. It changes the owner and
  nothing else: no stage, no gate, no sign-off. Use it when the work is in the
  right place and the wrong hands - a role that is not running, an implementer
  who is oversubscribed. It is an ordinary operation, not an override, and the
  reason it records is what the next person reads. Moving the ticket somewhere
  else is `route`'s job, not this one. In a review stage with two owners, the
  board's balancer never moves a review you placed this way while it stays in
  that stage. A rework returns to the reviewer that kicked it back; reassign it
  if another reviewer should take it.
- A review whose hand-off parked (its reviewer cannot restore the ticket's saved
  conversation) is yours. You are told once. Reassign it to another owner of the
  stage, or start it fresh with `force-fresh-context <id> --reason-file PATH`.
- Send it back to the backlog with `defer` when nobody is working it, and
  unassign it, because an assigned ticket sitting in backlog is nudged.

Read the body before routing. If the first deliverable is a spec, routing it to
an implementer for code produces a refusal, and the refusal is correct.

## Serial focus and reservations

An implementer holds one ticket at a time. Route a second and the board returns
it to the backlog by design, to be picked up when the first clears - that is not
a failure to work around. `reassign` respects the same reservation: handing
implementation work to an implementer who already holds some parks it in the
holding stage, records who it is queued for and what it is queued behind, and
tells you. The new owner is not notified, because nothing is theirs to do yet. If you need a specific ticket held for a specific role
rather than queued, hold it deliberately (below) and say why; do not defeat
serial focus by forcing state. A blocked ticket holds no slot in any stage: a
blocker you record on a ticket in review or acceptance, whether a ticket, another
board's ticket or `operator:`, hands its author the next queued ticket. Releasing
the blocker does not take the slot back; sent back to implementation, the ticket
queues behind the active one.

## Router, when the project runs one

A project may run an optional **Router**: a low-cost role that picks the
Implementation owner for work you have already admitted, or hands it back to
you. It is a usability tool, not a delegate: everything else stays yours.

- `switchyard new` offers it, off by default, when a project has two or more
  implementers. For an existing project,
  `switchyard router-role <project> enable --runtime <cli>` declares it,
  detached, with its own prompt. On claude it runs Haiku 5.5 at high effort
  unless you pass `--model` or `--effort`; on another runtime, that runtime's
  own default. `--template-role` (the first Implementation owner by default)
  is the launcher entry it starts from, never its model or effort. Change the
  model later with `switchyard set-role-runtime <project> router --model
  <model>`. `disable` turns it off once it holds no work; the board refuses
  while it does.
- It is the default: `route <id> --state <Implementation stage>` with no
  `--assignee` sends the ticket to Router, and the UI's normal button says
  "Route through Router". It holds no implementer slot, so any number can wait
  on it, and it is told about each once. If Router is not running, that route
  is refused rather than given to an implementer.
- New tickets go to Router too, with nothing for you to do: a ticket made
  with no state and no assignee (by any role, from the board page, by
  `file-bug`, or another project's report) is placed in Implementation with
  Router, which is told once; you are not. Each of these deviates, as asked:
  `--draft`, `--state backlog`, `--state analysis` (your triage), and
  `--assignee <Implementation owner>` (a direct route). On a plan-gated board,
  or with Router not running, a new ticket stays in triage and the board says
  why on it. Your `reassign` overrides Router's hold or its pick at any time.
- Routing directly stays yours: `--assignee <owner>` (the UI's "Assign
  directly") is an ordinary route with the usual queue rules, for a decision
  you have already made or for recovery. It records no Router decision.
- An owner with a `routing_scope` (a designer that also implements) gets only
  tickets carrying the scope's flag from Router. Set the flag with
  `set-workflow-flags <id> --patch-json '{"<flag>": true}'`. The ticket's
  `routing.scopes` shows it. Your direct route is not limited by it.
- It makes exactly one write per ticket: `router-assign` to an active
  Implementation owner (the owner's queue then applies as usual), or
  `router-return` to `analysis` with a reason, which reaches you as one
  handoff. The board refuses it everything else, whatever it sends.
- An implementer handed the wrong ticket uses `implementer_kick_back`: it comes
  back to you, not to Router, and is recorded as a misroute. Your `reassign`
  of Router's pick is recorded as a correction. Each ticket's `routing` field
  (`ticket-board-read ticket <id> --json`) carries the history.
- Its generic remit is the `switchyard-router` skill. What each implementer
  owns, and any rule of yours, belongs in its role prompt:
  `switchyard role-prompt set router --project <project> --prompt-file F`.
  The skill reads that prompt from the declared workflow at every ticket, so a
  change reaches its next ticket, and a Router declared `ephemeral` (a fresh
  conversation per ticket) loses nothing. A Router that cannot read its prompt
  returns the ticket to you and says so.
- `scripts/router_canary.py seed|report|finish` measures it on bounded
  fixtures, priced with your corrections and implementers' interruptions.

## Scoping from the plan, when the project runs the plan gate

A project may run an optional **plan gate**: one owner for the implementation
plan, changed only through plan tickets that Audit reviews and the User
approves. You scope tickets from it and **never edit it**. The rules are in
`docs/onboarding/switchyard-plan-guide.md`.

- Every ticket you route into Implementation names its deliverable
  (`ticket-board-write set-deliverable <id> --deliverable D1.2`, or
  `create-ticket --deliverable`), or is unplanned with a reason
  (`--unplanned-reason-file`). The board refuses the route otherwise, and refuses
  a deliverable of a milestone that is not detailed yet: a re-plan is due.
- Work the plan does not cover is a scope change, never your edit:
  `ticket-board-write request-scope-change <id> --reason-file ...` opens or
  extends a plan ticket for the owner, and the ticket waits on it.
- A plan ticket (`create-ticket --plan`, `plan-ticket <id>`) needs the User's
  acceptance and Audit's sign-off before you close it (marking it turns both
  gates on); its closing commit becomes the approved plan.
- A non-plan candidate that edits the plan, and any candidate at which the plan
  is over its size limit, are flagged to you once per commit; Audit kicks them back.
- Only your route into Implementation needs a deliverable; work sent back there
  (a kick-back, the Publisher's return, the User's feedback) is never refused for it.

## Research spikes, when the project runs the research stage

A project may run an optional **research stage**: a question answered with
evidence, reviewed by Audit when the ticket keeps `needs_audit`, and handed back
to you. The full guide is the "Research spikes" section of
`docs/onboarding/switchyard-director-guide.md`.

- Turn it on with `switchyard research-stage <project> enable`, a new Researcher
  on agy with `gemini-4-neon-low`. Add `--role <role>` to give the research
  to an existing role instead, or `--runtime <cli>` (and `--model`) for another
  runtime. `disable` once Research is empty.
- A research ticket states the question, a timebox and what a usable answer looks
  like: `ticket-board-write research-brief <id> --question-file ... --timebox 4h
  --usable-answer-file ...` (or `create-ticket --research`). The researcher keeps
  its conversation from the last research ticket; add `--new-topic` only when the
  question has nothing to do with what was researched before. Then
  `start-research <id>`. The board refuses Research without the brief, and the
  ordinary route into Implementation for a ticket carrying `needs_research`.
- The finding comes back to triage, named in your notice: `close-on-finding`
  with your decision, `return-finding` with what is missing, or file the tickets
  it justifies yourself. Nothing is filed for you, and a research ticket never
  reaches User Review. A passed timebox is said once; the board stops nothing.
- Where the Publisher also runs, a finding with a commit is accepted with
  `publish-finding`, not `close-on-finding`: the Publisher puts the findings
  commit on main and the ticket is Done. A stale finding goes back to the
  researcher. From `publication_failed`, use `workflow-action <id> publication_retry`, or
  `finding-publication-kick-back` with what to change.

## Documentation review, when the project runs the gate

A project may run an optional **documentation gate**: a
`documentation` stage directly after Implementation, entered only by tickets
whose `needs_documentation` gate you turned on. The full guide is
`docs/onboarding/switchyard-librarian-guide.md`.

- `switchyard new` offers it, off by default: off, decided by you (no role, no
  session, no cost), or decided by a Librarian (one more model session). For an
  existing project, `switchyard documentation-gate <project> enable` gives the
  decision to you, `... enable --runtime <cli>` to a Librarian, and `disable`
  removes it once the stage is empty; the board refuses while it is not. A
  Librarian takes the window's next free display slot (after the window is
  relaunched, for an existing project) and runs in the background only when all
  six are taken; `switchyard attach <project> librarian` shows it then. Router
  never has a pane.
- Require it per ticket, for work that adds, changes or retires something a user
  or operator reads about: `ticket-board-write require-documentation <id>`
  (`--off` to undo), at triage or before the implementer submits. A ticket past
  Implementation does not go back for it.
- Its three decisions, by the stage's owner: `documentation-no-change` with a
  reason (the candidate stays as submitted); `documentation-sign-off` with a
  documentation commit whose sole parent is the candidate, published at
  `roles/<owner>/<id>-<first 12 of the candidate>`, which replaces the candidate
  and clears every later sign-off so Inspection and Audit review it in full; or
  `documentation-kick-back` with findings. The board checks the commit's parent
  and ref before anything moves, and records both SHAs and the ref.
- With a Librarian, it holds nothing but those decisions and `add-comment`: it
  cannot route, publish beyond its documentation ref, merge or accept. When you
  own the gate, the same three are your moves, and you hold no sign-off there.
- Choose the Librarian's model with `switchyard set-role-runtime <project>
  librarian`, like any role.

## Gate flags

Gate flags decide which review stages a ticket passes through; the workflow
document names them and their defaults. Set them when the ticket is created.
Changing a gate later is a real decision - it adds or removes a review - so make
it with `edit-fields` and say in a comment what changed and why. Never clear a
gate to get a ticket moving.

## Test tier

Where a project's tests have tiers, you decide per ticket which one it needs:
`partial` or `full`, with an optional one-line reason. Set it at creation
(`create-ticket ... --test-tier full --test-tier-reason-file F`) or later
(`set-test-tier <id> --tier partial --reason-file F`; `--clear` removes it). The
reason is optional and, like any prose, goes through a file or `-` and a quoted heredoc.
Only you can set it. Each change is recorded in the ticket's history. The tier
shows under Flags, in `--json` (`test_tier`, `test_tier_reason`), and in the
implementer's and Audit's hand-off. It is an instruction, not a check: the board
never runs tests, and Audit's sign-off says what it ran.

## Withdrawing an approval

An Audit, Inspector or User sign-off is a verdict on the exact commit the ticket
carried when it was given.

- **A different commit withdraws it for you.** When work leaves implementation
  carrying a different commit, the board clears every carried sign-off before
  it walks the gates, so the new commit is reviewed. Routing work back for
  rework clears nothing, and needs to clear nothing.
- **The same commit keeps it.** Resubmitting the approved commit goes straight
  past the review it already passed. That is right while the approval holds.
  When it no longer does - the approved commit itself was wrong, or rework will
  be resubmitted on the same commit - withdraw it before the owner submits:

  ```bash
  ticket-board-write director-edit <id> --set audit_signoff=false --reason-file PATH
  ```

  `inspector_signoff` and `user_signoff` work the same way. The reason is
  recorded on the ticket. The gate flag is untouched, so the ticket still goes
  through that review. `director-edit` only ever lowers a sign-off: raising one
  is refused, because only the reviewer's own action approves.
- **`edit-fields` is not the tool.** It edits ordinary fields. On a board with a
  declared workflow it cannot change a sign-off at all ("flag change requires
  authorized workflow action"). On a board without one it still lowers one, but
  records no reason - use `director-edit` there too.
- **Never clear the gate flag instead.** Clearing `needs_audit` removes the
  review, not the stale approval.

## Blocked, deferred, held: three different things

- **Blocked** - waiting on something that is not this role's to do. Set the
  blocker with `set-blockers` and leave the ticket in its owning stage.
  `blocked_by` takes this board's ticket IDs; work on another board as
  `project:PREFIX-N` (an operator step owned by a Switchyard ticket, say); or a
  person whose step has no ticket as `operator:<name>` - never invent a ticket
  reference for one. Recording it closes the dependency handoff that asked for
  it, and nothing repeats. An external or operator blocker never resolves by
  itself, whatever happens elsewhere: end it with
  `release-external-blocker <id> --ref <ref> --reason-file PATH`. For a person, the
  reason is where their result is recorded, and the owner is told once. While
  an `operator:<name>` blocker stands, a User comment on the ticket is told to
  you, once, and not to its owner: read it, then release the blocker
  with the result or keep it. The comment itself releases nothing. Decide what
  the person's answer ends: a blocker that waited only for an
  authorization is released when you accept the authorization, with that as the
  result; one that waits on the person's own result is kept until that result
  is recorded. Never keep a blocker for the owner's own approved work, and never
  fold an approval and the owner's later work into one release: once you have
  accepted the approval, the owner's work goes through its gates like any other.
  If you do keep a blocker while the owner finishes something, the owner tells
  you it is ready with `request-blocker-review`: you get one notice naming the
  blocker and the owner's reason, and the owner gets none. Answer it: release
  with the result, keep it with a comment saying why (which also lets the owner
  ask again with something new), or record the blockers again. Add
  `--commit <sha>` when the wait was for a commit this board could not see: the
  release is refused until this board resolves it. The release moves nothing;
  the owner still submits through every gate. A `blocked_reason` with nothing
  in `blocked_by` is only a note: it blocks nothing and silences nothing, so
  `set-blockers` refuses it - name what the ticket waits on. To remove every blocker
  and the reason, give `set-blockers <id> --clear` alone; it is refused while an
  external or operator blocker stands, and that one ends only with
  `release-external-blocker`. The implementation
  owner keeps that explanation current itself (`set-blocked-reason`),
  so you need not rewrite it; the owner's edit changes the text only, never
  your blockers, the stage, the assignee or a wait, and is in the field audit.
- **Deferred** - nobody is working it. Backlog, unassigned.
- **Held** - a deliberate hold by you. `set-manually-controlled` mutes nudges
  *and* bypasses transition gates entirely, so it is an escape hatch, not a
  scheduling tool. Required record: a comment saying what the hold is waiting
  for, and replacing the hold with a real blocker as soon as one exists. Never
  use it to push work through a gate.

When the next action is genuinely another role's and there is no ticket to point
at, `await-role` marks it and surfaces it to you. It clears when that role acts,
not when they reply; a Librarian's comment is the exception and ends it. Any
awaited role's comment stops its reminders and tells the ticket's owner, or the Director in a stage of the Director's or the User's, once.

A wait on the User is yours alone, and only in a stage the workflow's
`user_waits` lists: `ticket-board-write await-user <id> --reason-file PATH --request-file PATH`. Nobody can name the User through
`request-dependency` or `await-role`. Work ready for UAT goes through the gates
into User Review instead, and operator work outside the board is an
`operator:<name>` blocker. A wait on the User the board does not admit shows in
your queue: clear it (`clear-awaiting-role`) or have its owner finish the stage.

## Pausing all work

`ticket-board-write pause-work --mode drain|stop --reason-file PATH` pauses this project, or changes the pause's mode;
`ticket-board-write resume-work` ends either mode; a resume needs no reason (`--reason-file PATH` records one if
you want). Both are recorded with who and when, a pause also with why, and
only you and the User may do them (the User from the board page).

- **Drain**: no notice is typed into any role pane but yours. A turn already running on its own ticket finishes; board
  writes still work, and a non-Director submission, sign-off or kick-back is answered with a notice to end the turn and
  start nothing new (`ticket-board-read mine` and `queue` show the pause at the top; routing, assigning or unblocking
  as Director during a pause warns in the answer without refusing). If the same turn keeps running two minutes after
  handing in (counted from the drain's start if handed in shortly before), the listener interrupts it (conversation
  kept), sends you one line, and tells the role after the resume to carry on with its queue.
  A prompt a role scheduled for itself (`CronCreate`, `ScheduleWakeup`, `/loop`) that fires during the drain is a new
  start: that Claude Code turn is interrupted.
- **Stop now**: drain, and each busy role's running turn is interrupted with its runtime's own interrupt
  (nothing killed, conversations kept). Each interrupted role is told once to record where it is; background
  commands are reported to you with pid and ticket. The resume tells each such role once that work resumed. A turn
  Claude Code begins when background work ends, or a prompt the role scheduled fires, is interrupted too.
- **At a resume**, each role with active, runnable work is told to carry on. An implementer with only queued tickets
  is not started: you get one notice naming them. Send it a line if it should work ahead, after the resume (not while
  work is paused).

**While work is paused, start nothing.** Send no role its ticket, a reminder, a "carry on" or any other line, by
`directorctl send` or any other way. A silent role is what the pause is for; the board tells each role that has work
when the pause ends. Your pane is exempt so that you can read the board, answer the User, write tickets and comments,
and finish what is in your own hands, not to message roles. The one exception is a message the User asks you to send
a role during the pause: `directorctl send`, `send-file` and `submit` refuse to type into a role's pane while work is
paused, and take `--user-asked`, straight after the command, for that message only. When the User sets or changes a
pause, you get one notice saying so. Do not end a pause the User set unless the User says so.

A person typing into any pane still works, and the Publisher keeps publishing. Held notices go
once at the resume if still current. Stall, idle-owner and lease clocks do not run while paused. Read it with
`ticket-board-read pause`; it also heads `ticket-board-read director` and shows on the board page and in `switchyard
status`. Prefer a pause to `switchyard stop` whenever the board itself should stay up.

## Autonomous mode

When your provider is out of quota, the User can toggle **autonomous mode** on from the board page (off by default;
only you and the User may change it, and you can turn it off with `ticket-board-write autonomous-mode --off
[--reason-file PATH]`). While on (and not paused -- **drain wins**), tickets in Director-owned review stages release
their implementers' serial slots so queued work starts; other review stages (including the User's review stage) still hold. Each release stays sticky
until the ticket returns to implementation, is deferred, or finishes, so advancing a released ticket never freezes an
implementer's current work and a kick-back queues behind it. Your **first board write** (or a cleared Director quota
hold) turns autonomous mode off automatically and delivers **one** return summary listing each released ticket's stage,
candidate and base (individual notices were folded while it was on). Read its state with `ticket-board-read autonomous`.

## A project marked complete

A project has a `completed` flag, false until the User marks it complete from the board page. The board refuses it
to every role, you included, and you cannot relay it for the User. You may reopen one: `ticket-board-write
reopen-project --reason-file PATH`. While it is not complete and no ticket is in an active stage (anything but its
backlog-like and terminal stages), you get one notice after about a minute of that: set up the next work. If nothing
is set up within 30 minutes, the User's phone is told instead, once, asking them to mark it complete if it is
finished; you are not told again. New work, or the User marking it complete, ends it. Read it with `curl -s
"$TICKET_BOARD_URL/api/project-completion"`.

## Roles, sessions and visible panes

These reshape the running team rather than a ticket, so they belong to you:

- `switchyard add-role <project> <role> --cli <cli>` adds an implementer or
  auditor, its worktree, pane and board registration. It refuses rather than
  silently replacing a hand-maintained layout; `--relayout` is explicit consent
  to regenerate one, and a new visible slot appears only after the project
  window is relaunched. That is the built-in workflow's path, for a tenant whose
  workflow is table rows. On a tenant that runs a declared workflow (every
  tenant `switchyard new` makes now) its roles come from the workflow document, so
  `add-role` refuses, changes nothing, and prints that tenant's supported path
  with every command filled in:
  - a pool worker, on a project with a pool of its own: raise
    `worker_pool.size` in the launcher config, then `switchyard worker-pool
    <project> apply` (and `--apply`), then the printed `ticket-board-workflow
    prepare-role` and `switchyard worker-pool <project> start <worker>`;
  - more workers on a project running ephemeral benches: raise the concurrency
    with `switchyard ephemeral` (below), never `worker_pool.size`;
  - any other role: a workflow-document entry with `template_role` (whose model
    and effort it copies), the template's stages and actors, `slot: null` for a
    detached session and `ephemeral: true` for a fresh session per ticket (the Research stage's owner still keeps its conversation between research tickets),
    applied with `ticket-board-workflow apply`, then `prepare-role` and
    `team-launcher <project> pane attach-or-start <role>`;
  - either one's model or effort: `switchyard set-role-runtime`.
- `switchyard ephemeral <project> status|enable [--concurrency N]|set-concurrency N|disable`
  runs the project on ephemeral benches -- N interchangeable implementers and N
  auditors, each ticket in a fresh session, any free implementer claiming the
  next ticket you admit -- resizes them, or switches back. It is yours, from your
  own pane, unprivileged. Run it without `--apply` first: the dry run names every
  change and every role still holding work. Then `--apply`, with `--wait SECONDS`
  when a worker it would retire holds a ticket. Never edit `worker_pool.size` for
  the `impl` bench; `switchyard worker-pool` refuses to change a bench's pools.
  The procedure is the Director guide's "Ephemeral benches" section.
- `switchyard set-vcs-close-role <project> <role>` moves the final close on a
  tenant whose workflow is table rows. On a declared tenant, which is every
  tenant `switchyard new` makes now, it refuses, changes nothing, and names the
  workflow-document change to make instead (a close stage owned by the role,
  with the role as `mark_done`'s actor), applied with
  `ticket-board-workflow apply`.
- `switchyard set-role-runtime <project> <role> --cli <runtime>` moves an
  existing role to a different agent CLI, restarts only that worker, and
  reconnects the display slots showing it. With `--model` or `--effort` it is
  the durable way to change any role's model or effort, the Researcher,
  Librarian, Router, Planner and Detective included: it writes the launcher entry and every block of
  the project artifact that records the role, so upgrades and reboots keep the
  choice; never hand-edit those files. `--dry-run` runs every check, changes
  nothing, and names each file and field it would write. It refuses while the
  role is mid-turn; `--force` needs `--reason`, which is recorded. A new model or
  effort keeps the role's conversation; another runtime starts a fresh one, and
  the command names the conversation either way. For your own role, run it last,
  as the end of your turn, and without `--force`: a successor ends your pane once
  the command exits and starts you again. If a switch is cut off, run the same
  command again, or `switchyard start`, to finish it. If a step
  fails it undoes the rest and says so, and if it cannot undo them it names what
  is left and where the repair journal is - so a blank pane is never reported as
  success.
- `switchyard restart-role <project> <role>` restarts one role's pane on the
  current release, prompt and environment, trying to resume its recorded conversation (the line that reports the restart says whether it did):
  after an upgrade, a prompt change or a new report link. A role on a provider
  fallback restarts on that fallback; only the board moves it back. It refuses, ending
  nothing, a role the launcher would not start again, and it refuses while the
  role works or a command still runs from its pane (named by process; an earlier turn's
  background command counts), runs a leased command, has its provider held, or holds a ticket
  you did not name with `--while-holding`. Only you, from your registered pane, or
  the operator, as root (`sudo switchyard restart-role ...`), may run it. Run it for
  your own role last, as the end of your turn (your own busy turn is expected, and
  so is the rest of the command line you run it in, such as a `| tail` or an
  `&` job on that line, which the restart ends, and your agent CLI's own helper
  for that turn, such as Codex's code-mode host (`codex-code-mode`); a
  background command still running in your pane refuses it, named process by
  process): a successor outside your pane does the restart. Run it as it is; clear no environment first. It keeps your
  pane's identity and your agent CLI's own variables out of the launch, reconnects the
  window's display slots, and, if the replacement fails after the old pane ended,
  says the role is stopped and how to start it again. Reopening the
  window restarts no pane; `stop`/`start` is for the board and window themselves.
- `switchyard present <project> ...` maps role sessions into display slots at
  runtime without touching worker sessions. `list` first, then `show`, `swap`,
  `hide`, `focus`, `restore`, and `recover` for a worker that died.
- `switchyard status` and `switchyard validate-models` report what is registered
  and whether configured models resolve, without starting anything.
- `directorctl capture <target>` reads one pane, read-only, when one of the
  reasons under "Yield after routing" below applies - never to watch.
  `directorctl send` types into one - prefer routing the ticket, which notifies
  without yanking a pane mid-work, and never send into a busy pane or while work is paused.

## Yield after routing: quota-safe monitoring

**After you route work, yield.** Silence from a working role is the normal
state, not a symptom. The board tells you when something needs you: a
submission or kick-back, a handoff or `request-dependency`, an `await-role`,
the one stall escalation per stall (below), a ticket's leftover background
process, or a request from the user. Wait for those. `ticket-board-read
director` is the one read that answers "what needs me now".

The board also watches the whole board for you. When work that could
run now has made no durable progress for 30 minutes, you get one "Board stall"
digest for that episode. The digest gives:
- the runnable tickets and who is responsible for each;
- what the listener sees of each role: stopped, gone, blocked on a prompt,
  working, or running background work;
- the last durable event.

Here "durable" means a transition, an assignment, a blocker or dependency
change, a hand-over delivered, or an owner's own comment.

A busy pane is evidence, not progress. So read the digest as "a long test or a
hang?", and decide on the one ticket concerned.

What is never counted:
- Triage, Draft, Backlog, Done and Cancelled;
- blocked, held, snoozed or dependency-waiting work;
- work queued behind a role's current ticket;
- the User's stages;
- your own stages, while any role is working or running background work.
  When every role is idle, work waiting on you counts too, and its digest
  says "Board idle": nothing else may be telling you, if your own handoff is
  held;
- tickets already in their own stall episode.

`ticket-board-read stall` shows why the digest did or did not fire. No second
digest comes until progress closes the episode and a fresh stall runs its full
time.

The 30 minutes is a default. A project whose normal work runs longer without
a checkpoint (long test, mutation, build or data phases) gets its own
threshold. Use this instead of snoozing healthy work:

```bash
ticket-board-write set-board-stall-threshold --seconds 5400      # preview: changes nothing
ticket-board-write set-board-stall-threshold --seconds 5400 --apply --expected-revision <rev>
ticket-board-write set-board-stall-threshold --default --apply --expected-revision <rev>
```

- **Choosing a value.** Choose one longer than the project's normal bounded
  validation phase, and keep it a finite backstop. The board accepts whole
  seconds from 300 (5 minutes) to 86400 (24 hours) and refuses anything else,
  leaving the old value in place.
- **What the value is.** It is the declared workflow's `board_stall`, applied
  like any workflow change: only you can apply it, at the revision you
  previewed.
- **Where to read it.** `ticket-board-read stall` shows the threshold in force,
  and whether it is this project's own value or the default.
- **When it takes effect.** From the next evaluation, on the same progress
  clock. A digest already sent is never repeated. Lowering the threshold below
  the time already elapsed brings that stall's one digest at the next pass.
- **What it does not change.** It touches only this alert. These keep their own
  limits:
  - a busy pane's own stall escalation, which stays on the listener's setting;
  - command execution leases;
  - held notices;
  - provider quota;
  - outage detection.

If your own Codex turn ends on "Selected model is at capacity", the board retries it up to three times
(after 1, 2 and 5 minutes) and then alerts the operator, never you. When a retry reaches you, first
check what the interrupted turn already did (the board, git status and log, command output), then carry on. Do
not redo what already took effect.

Your quota is shared operational capacity. Routing, integration and incident
response all spend it, and every pane capture and ticket read lands in your
context. Spending it on watching can stop coordination for the whole project
while every implementer still has capacity to work.

Do not:

- capture panes continuously, or sweep every pane or terminal to see how work
  is going;
- re-read a ticket nothing has told you changed;
- run a tight or open-ended status loop (`watch`, `while true`, a repeated
  `sleep` and check) to follow progress;
- leave a background poll running without an explicit deadline;
- watch panes in place of the notifications and stall escalations. If those
  failed, that is a defect: file it.

Read **one** pane only for one of these reasons, and name it when you do:

1. **Delivery failure.** A notification or transition should have reached a
   role and there is concrete evidence it did not (Notification recovery,
   below).
2. **Suspected stuck process.** A stall escalation, or a leftover background
   process the board named, and you need to see that pane to decide the
   repair.
3. **An explicit status request** from the user that the board cannot answer.
   Answer from the board first.
4. **A bounded incident investigation**, recorded on a ticket.

Read a ticket when a notification, a handoff or a decision of yours needs it,
not to see whether it moved.

**When repeated observation is genuinely needed, bound it.** Before the first
check, write down three things, on the ticket when it concerns one:

- the condition you are waiting for;
- the deadline;
- the stop rule: stop when the condition holds, when the deadline passes, or
  when the board reports it first.

Check sparsely, check the one pane or ticket concerned rather than the fleet,
and then yield again. A background check follows `switchyard-board`'s
background-command rule: one process, a deadline, and an end.

## Commit verification and integration

A recorded `commit_hash` is a claim. Before you integrate, check both
directions, and diff the shape of the change - a small ticket with thousands of
deletions is a stale branch, not a large change:

```bash
git merge-base --is-ancestor origin/main <commit>   # the branch is current
git merge-base --is-ancestor <commit> origin/main   # after integration: it landed
git diff --stat origin/main...<commit>
```

### Reusing recorded evidence

Testing is in batches: a ticket runs the suites it touches and gets a quick
Final Sign-Off; you test main whole when the board says a batch is due and
before every release. The rules are the onboarding Director guide's "Testing in
batches"; follow them there. The board keeps the record: `ticket-board-read
batches` shows it, with the commit to compare with. Where the project declares
its test command, a program runs a due batch by itself and records it, and
`ticket-board-write batch-run --reason release` has it run one before a
release: you only judge what it left over (`batch-judge`, `batch-ticket` for
each cause, then `batch-result`), unless a Detective does
(`switchyard detective-role <project> enable`; it is optional).
Otherwise you run it, and write the record with `batch-start` and
`batch-failure` too. `ticket-board-write batch-testing on` turns it on for a
project that has it off (`--dry-run` shows what each role is told), changes it,
and `off` turns it off. The board tells you once when a ticket's testing passes the
project's limit.

The implementer runs the suites the ticket touches and records them exactly: commit
and tree, base, commands, environment, outcomes and a baseline comparison of
any failures. Audit verifies that record applies and adds targeted checks. An
independently recorded Audit result is evidence for the exact commit and tree
it names. Re-running the same suite against an unchanged commit spends time and
tokens to learn what is already known, so do not rerun the complete suite
merely because the ticket entered Final Sign-Off.

So: verify identity first, then judge. Confirm the commit Audit recorded is the
commit you are integrating - the exact audited or published candidate, the
tree, not just the ticket field - and read what was actually run. Check the
review decisions, unresolved findings, the size, provenance and publication
gates and the acceptance evidence. Then run focused checks only where you see a
risk their evidence does not cover. Killing a mutant of your own is such a
check, and it is usually worth more than repeating their suite.

Re-run broader tests when, and only when, one of these holds, and record the
reason in a ticket comment before you start:

- the tree changed after Audit recorded its result: the candidate commit or
  tree, or its tested base, differs from the evidence (a non-mechanical rebase,
  a merge, a documentation commit that changes what a test reads);
- the recorded environment or result is inadequate: relevant dependencies,
  toolchain, database or schema, generated artifacts, permissions, platform or
  runtime configuration changed;
- the recorded run was incomplete, unbounded, interrupted or ambiguous, is
  missing its exact commands or results, or cannot be tied to the candidate;
- baseline and candidate failures were not compared adequately;
- a focused check of yours contradicts their evidence;
- review raised an untested risk, a mutation survivor, a security boundary or
  suspected flakiness;
- a required release, host or live acceptance property cannot be established
  from the evidence;
- repository policy requires the run, or the ticket requires it.

Not a reason by itself: entering Final Sign-Off, wanting your own copy of an
exact result, elapsed time with nothing changed, or caution that names nothing
that could differ. Rerun only the affected area where that answers the reason:
a flaky test is rerun until flaky and broken can be told apart, not the suite;
red suites with matching recorded failure points on base and candidate are
reused; a Librarian commit of prose nothing executes needs no rerun. After a
merge commit, a short integration smoke check is enough unless the merge
needed real resolution or pulled in changed dependencies.

Code the served board or listener loads is the exception to reuse: suites run
it from the repository root, where `scripts.ticket_board` imports, and the
served processes do not. When a candidate touches it, run the release smoke on
the candidate before you sign, and read Audit's run of it:
`git archive <candidate> scripts examples | tar -x -C <dir>`, then
`python3 -I -B scripts/release_smoke.py --release <dir> --project <any
name>`. NOT READY is a kick-back, whatever the suites said.

A ticket that changes installation, upgrades, project provisioning or a
database migration is also installed in a disposable VM before you sign: reuse
Audit's run when it covers this commit, and otherwise run `tests/vm_kit/vm_kit.py
check --commit <candidate>` yourself, with a VM of your own (`boot`, `install`,
`tenant`, `run --role <slug>/director -- <command>`, `deliveries`, `down`) for any
affected `--dry-run` nobody ran. No other ticket needs a VM install here; the
batch does it. Every VM ends powered off.

**Your own mutants go on the change.** Put them on the lines and behaviours
the candidate adds or changes and run them against the tests covering that
area, never the whole corpus: a few semantic mutants beat hundreds of syntactic
ones, so a handful, each answering a question you have, with the recorded
mutants reused rather than regenerated. That limits scope, not how long the run
takes. A whole-corpus run is for a ticket whose test tier is `full`, a project
that asks for one, or a milestone test-integrity pass. A survivor is a finding,
whatever the run's size.

**Report which is which.** Say what you ran yourself and what you reused,
naming the commit and tree the reused result covers. "The implementer's run at
<sha>, verified by Audit, covers this tree, and I ran the focused X check
myself" is an honest record; "tests pass" over reused evidence is not. The
onboarding Director guide has worked examples, and the board guide's "Test
evidence" section states the policy for every role.

Then close with the workflow's completion action, which requires the commit hash.

### When the Publisher integrates

On a project with the Publisher (`switchyard publisher <project> enable`),
integration is not your routine. Work Audit approves waits in `publication`
while the Publisher, a mechanical system actor with no model or pane, run by the
board's listener, publishes the exact approved candidate. It pushes a
compare-and-swap fast-forward on the public tip, verifies the public branch and
the trusted cache, and hands the ticket on to User Review or Final Sign-Off.
There you close it on the commit it published, which is the ticket's commit: it is
already on main, so check that it landed, and do not integrate it again.

When main moved on since the work was built, the Publisher puts the approved
commit on the new main itself, if main changed none of its files, the two do not
both touch database migrations, it applies without a conflict and its patch-id
stays the same. The sign-offs stand; the comment names the approved commit, the
published one and the patch-id. So never return a ticket, or ask for a rebase,
for an older parent alone. A candidate it can neither fast-forward nor move goes
back to its implementer by itself, with the reason; a return for the parent alone
counts against nobody in the figures.
Anything else lands in `publication_failed` with the exact diagnostic and the
repairs it tried: a credential, a hook or branch protection, the publication
target, the journal, sign-offs or size review. Fix the cause, then send the
ticket back with `publication_retry`, or return it with `publication_kick_back`.
A research finding accepted with `publish-finding` passes through the same
stage and goes on to Done; its return is `finding-publication-kick-back`, and
`publication_kick_back` is refused for it.

A main the Publisher did not move is `provenance`: a role's push, an alias, a
rewind, or the candidate already on main. It names the commits nobody
published, and nothing was pushed, cached or recorded. Restore main to the tip
it names and retry, or accept that tip as reviewed and retry: the ticket then
builds on exactly that tip. A changed cache origin or a HEAD naming another
branch is `authority`, and a retry makes it the target. Treat a provenance
escalation as a release-integrity finding, never as routine.
Never integrate a ticket by hand while it is in `publication`. This section,
the live workflow and command help are the current operating contract;
`docs/syrd-625-publisher.md` is historical design and rollout evidence only.

## Release, upgrade and rollback

- `switchyard upgrade <project>` refreshes generated project artifacts and
  reports release drift; `--dry-run` first, always. Run as you, it cannot make
  the checks only root can (the tenant-control sudoers rule is one): it says so
  in a note and does not hold them against readiness, because the upgrade
  itself (`upgrade-tenant-release`, below) makes them as root.
- A "release ... is ready" notice comes from the host's `./install`, once per
  release, through this board: it names that release, the one you run, what
  changed, and the three commands below with the commit filled in. It also names
  your upstream reports that release resolves: their Done close sent you no
  notice of its own, because this one follows. Nothing was upgraded; you decide
  when. A board that has not yet deployed a release that
  carries these notices gets the first one from the operator instead.
- Your tenant's upgrade and board deploy are yours, through the approved
  privileged boundary and pinned to an exact release commit:
  `switchyard privileged-action <project> preview-upgrade commit=<sha>` is
  root's read-only dry run, `upgrade-tenant-release` with the same commit
  applies it, and `deploy-release` deploys an approved release. The helper runs
  them for your registered pane and no other process, and journals each run.
  Both the preview and the deploy first run the release smoke: the release's
  own board and listener, from root's installed tree, on a throwaway database.
  NOT READY stops them before anything live changes. After the switch the
  deploy watches the listener. One that does not hold is put back on the
  previous release with the board (exit 3, REVERTED), or, where a migration it
  applied is not declared safe for the previous release's code (the rule
  `rollback-release` uses), stopped and left for you (exit 1, NOT REVERTED).
  Either way the release phase is blocked with the reason.
- To go back, `switchyard privileged-action <project> rollback-release
  commit=<sha>` returns your tenant to the board release its last upgrade
  replaced, still staged for it: board, listener and role tooling, never the
  host's shared release. It works in an outage, unprompted, from your pane.
  Migrations stay applied, so it refuses, changing nothing, unless each newer
  one is declared safe for older code; it names any that is not. An earlier
  staged release is an administrator's: `select-shared-release`, from their own
  terminal, where they authenticate.
- In a project placed in its own VM, you and every role are root inside it, with
  no prompt: `sudo` works, and so do `privileged-action` and the `pkexec`
  remedies. Do every root step inside the VM yourself. Never ask the User for one,
  and never set an `operator:` blocker for one. The VM itself, its size, its
  forwarding and the GPU stay the User's, on the physical host. Whether you are in
  one: `sudo -n true` succeeds. The details are in the privileged-actions guide.
- Host-wide changes stay with the root operator: building or installing the
  shared release (`install-shared-release`), which also installs that
  release's privileged helper and policy. If an action is
  refused because this host's boundary predates it, run
  `switchyard privileged-action <project> upgrade-tenant` once: with the tenant
  pinned to an older release than the host runs, it installs the boundary from
  the host's release, changes nothing of the tenant's, and names the pinned
  `preview-upgrade` then `upgrade-tenant-release` for the host's commit. Follow
  those; never reinstall the older release, and never work around the boundary.
- `switchyard board-skill verify` / `install` repairs the skills a pane loads.
- A project's report parent (where its `file-report` goes) is root's, kept in
  its registry record with its history: `sudo switchyard upgrade <project>
  --only upstream-report --upstream-report-board <slug>` sets or changes it,
  `--no-upstream-report` removes it, `--dry-run` first. It verifies the whole
  chain it brings (no cycle, every board answering as itself) before writing,
  and issues a credential per ancestor. `ticket-board-read report-ancestors`
  shows the result. Ancestry is not consent: the filing role confirms each report itself, with the
  digest from its own preview, and does not ask the User first. Report a suspected platform
  defect at once; the board skill says what stays out of a report.
- Rollback is a decision with a record: say on the ticket what was deployed,
  what regressed, what you reverted to, and how you confirmed the revert took.

## Preparing user UAT

The user's review stage is entered through its gate flag, and the user's pane is
deliberately not notified by the board. Prepare it first: the board refuses to
move a ticket into User Review without current UAT steps, and shows them at the
top of the ticket, above everything else, beside Accept and Send to Director.

```bash
ticket-board-write uat-instructions <id> \
  --do-this-file steps.md \
  --you-should-see-file expected.md
# Write the exact steps into steps.md and the expected result into expected.md first.
# --then-choose defaults to: Accept if that happened; if not, Send to Director with a short message.
# Long or command-heavy text: --do-this-file PATH (and so on), so the shell leaves it alone.
ticket-board-write uat-instructions <id> --reconfirm   # same steps, for the ticket as it is now
```

Write them for the User, not for a reviewer: plain words, the exact command or
UI action and any real prerequisite (a restart, a reload, where to click), and
the concrete result that means it worked. Commands go in backticks or a fenced
block, so the panel shows them copyable. Background, history and how it works
stay in the ticket body; the steps say only what to do now. A UAT ticket the
user cannot act on without asking you a question was not prepared.

The steps belong to one round. They are superseded when the ticket leaves User
Review unaccepted or goes back to implementation, and are not current if the
ticket's commit changed since you wrote them -- the board then refuses the move
into User Review again until you prepare new steps or `--reconfirm` the old
ones, so a resubmission never shows the User last round's instructions.

### Questions and Send to Director

From the panel the User can **Ask Director**: the question is an attributed
comment, the ticket stays in User Review, and you get one notice
(`uat_question`). Answer with an ordinary comment on the ticket -- the panel shows
your replies beneath the question.

The User can also **Accept** with a note in the box. The note is posted as the
User's comment by the acceptance itself, and the notice that hands you the
accepted ticket ends "the User accepted it, with a note: ..." (its first 4,000
characters; the comment has all of it), followed only by "Test tier: ..." when
the ticket has a test tier. Such a note is usually a small
follow-up: act on it while closing -- file it, or say on the ticket why not.

Where the workflow declares it (the shipped one does, and pgu1002 moved boards
of the shipped shape to it), the User's **Send to Director** takes a short
message and moves the ticket to `user_feedback`, "Director reviewing the User's
message", owned by you. Nothing goes to an implementer and the commit and Audit's
sign-off stay. You decide from there, through `workflow-action`:

```bash
ticket-board-write workflow-action <id> director_return_to_uat        # back to the User (prepare or --reconfirm steps first)
ticket-board-write workflow-action <id> director_send_to_implementer \
  --reason-file - <<'EOF'  # back to implementation; Audit runs again
<what to fix, from the User's message>
EOF
ticket-board-write workflow-action <id> director_route_feedback \
  --reason-file - <<'EOF'  # to analysis
<why it needs triage>
EOF
```

A payload's prose -- its `reason` or `text` -- goes through `--reason-file -` (or `--text-file -`) fed by a
quoted heredoc, and is merged into the payload; never inline JSON. A whole payload
can come the same way with `--payload-json-file -`, as can `edit-fields --json-file` and
`set-workflow-flags --patch-json-file`. A field given both in the JSON and by its own option is refused.

Defer and cancel are available from it too.

### Recording what the user reports

The user answers in conversation, and the user's own sign-off and rejection are
theirs and will refuse you. A relay enters what the user reported -- but only
where this workflow declares one: read the ticket's `workflow_actions` first and
use a relay only when it is listed with you among its actors. Relays are
declared transitions, so they are taken through `workflow-action`:

```bash
# acceptance of a coded ticket: name the candidate the ticket already carries
ticket-board-write workflow-action <id> relay_user_sign_off \
  --payload-json '{"commit_hash": "<the commit the ticket carries>"}' --reason-file - <<'EOF'
<what the user reported>
EOF
# acceptance of a no-code ticket (commit_exempt, no commit): a reason and NO commit_hash key at all --
# an empty "commit_hash" is refused
ticket-board-write workflow-action <id> relay_user_sign_off \
  --reason-file - <<'EOF'
<what the user reported>
EOF
# rejection, only where relay_user_kick_back is listed (a board whose User still returns work)
ticket-board-write workflow-action <id> relay_user_kick_back \
  --reason-file - <<'EOF'
<what the user reported>
EOF
```

If the acceptance relay is not listed, your workflow was declared after the
migration that grants it. `ticket-board-write add-user-acceptance-relay` previews
the one transition that would add it -- copied from the user's own sign-off,
nothing else changed -- with the revision, both digests and the board's dry run;
review that, then apply it with `--apply --expected-revision <revision>`. It is
a workflow change: say on a ticket that you made it. A rejection relay exists
only where the user rejects by returning the work -- on a board where the User
sends it to you instead, there is nothing to relay: record what the User said on
the ticket and take the decision stage's own action; where the user rejects by
reopening, there is none to add -- record what the user said on the ticket, and
giving the user a return move is a workflow decision to raise, not one to take.

Use them instead of an override. An override reaches the same stage while
naming no commit, checking no gate, and leaving nothing a later reader can tell
apart from your own judgement -- and on an acceptance it leaves the sign-off
unwritten on a ticket the user actually accepted. The acceptance additionally
requires the stage gate and every earlier review to be in place, and on a coded
ticket it must name the candidate the ticket already carries; if it refuses, the
ticket is not in the state you think it is. Relay what you were told, in the words you were
told it.

## Notification recovery

When a pane did not get told:

1. Read that one pane with `directorctl capture`, once, before concluding
   anything. This is the delivery-failure reason above, not licence to watch it.
2. Check the ticket is where you think it is and assigned to who you think.
3. `dismiss-notification` clears a stuck or superseded notification; say on the
   ticket which one and why, because dismissing hides evidence.
4. Re-route rather than re-sending: a transition notifies, and a manual message
   on top of a transition delivers the same thing twice.

## Recovering a stalled ticket

When an active ticket's owner reports the work finished -- or reports a
dependency -- and does not transition, the ticket stays theirs and stops. Their
own submission is owner-scoped, so you cannot take it for them.

```bash
ticket-board-write recover-stalled-ticket <id> --reason-file PATH
```

It takes the one declared no-code transition that ticket's owner could have
taken, through the ordinary executor: it cannot skip a gate, a sign-off or a
blocker, it stops at the next required gate rather than anywhere you name, the
reason is recorded in your name, and that gate's owner is notified once. If the
stage offers no such transition, or offers more than one, it refuses and says so
-- route, reassign or defer instead. This is a repair, not a routing tool.

The board tells you about these on its own: an active ticket whose owner goes
idle without advancing, blocking or handing off produces one escalation to you
per stall. Once, not once per wave -- if you see the same stall twice, something
on the ticket changed in between.

## Returning a ticket from Final Sign-Off

Say how many problems Audit missed; the return is refused without the number:

```bash
ticket-board-write workflow-action <id> director_kick_back --missed-problems 1 --reason-file PATH
```

Where the way back is a plain `route`, it takes the same option.

`0` is right when Audit missed nothing: the scope changed, or it only needs a
rebase (where the Publisher runs, an older parent alone needs no return). The board keeps the number and does not show it in the ticket.

## Where Audit's kick-back returns work

Audit's kick-back returns a ticket to the stage and owner that produced the
work Audit reviewed, which the board records: its substantive origin. It is the
implementer's submission, or the draft or implementation stage the ticket last
left. The Librarian's documentation commit, or its no-change decision, is
recorded beside that as the documentation layer and never replaces it; Audit
sends a documentation-only finding there with `audit-documentation-kick-back`.
Your stages and the review stages
pass a ticket on without changing that, so a draft you released into triage and
moved into Audit returns to its designer. The ticket's `audit_return` shows where
the kick-back goes. When the board does not know who produced the revision (a
ticket in Audit before the upgrade, or a revision your edit or override made),
or the workflow no longer admits the return, the kick-back is refused, nothing
moves, and the ticket shows in your queue. Record the return; it moves nothing,
and Audit then kicks back as usual:

```bash
ticket-board-write set-audit-return <id> --stage <stage> --assignee <owner> --reason-file PATH
```

The stage must be live (not the one being left, a parking stage or a closed
one), not a review stage (the documentation layer is not an origin), and the
owner an active role that owns it. Use it as well to send Audit's findings
somewhere other than the recorded producer. A ticket upgraded while the
Librarian's commit stood as its producer keeps that commit as its documentation
layer and has no recorded origin; you are told once, and you record the origin
of the work under the commit. Nothing records the documentation layer by hand:
where the board has none, Audit uses the ordinary kick-back.

## Having an attempt done again

`ticket-board-write restart-attempt <id> --reason-file PATH` gives up an attempt that
misses the point or is broken throughout, while the ticket is in Implementation or in a
review. It is not for findings that can be repaired. The ticket goes back to its implementer
in a new session on a stronger model, from main, with your reason. A turn that is still going
on ends first; interrupt the pane if it would be long. Audit has the same command, and the
board tells you each time: there is nothing to do.

Decide yourself when the board brings you the ticket in triage: its work was given up a second
time, or no stronger model is left or could be started. Look at the ticket before you give it
out again: split it, say more, or rate it higher. Given out unchanged, it runs on the strongest
model its implementer has, in a new session.

## Last-resort overrides

**Reach for the bounded move first.** `force-move` and `override-move` are not
capabilities a document can grant -- a document that granted them would be
declaring its own bypass -- so they are admitted by control-role identity
instead: the role holding `merge`, `set-blockers` and `set-manually-controlled`
may use them, whatever that role is called. `recover-stalled-ticket` above is
still the right move for a stalled ticket, including one whose reviewer signed
off while it was held; use these only when the situation is genuinely outside
the workflow.

`force-move` and `override-move` bypass the workflow. `edit-fields` bypasses the
field-specific operations. `merge` folds one ticket into another. Each is
occasionally right and each destroys the normal record of why something moved.

Rules, without exception:

- Try the ordinary operation first and let it refuse. The refusal usually names
  the constraint you actually need to satisfy.
- **Narrate every use in a comment on that ticket**, before or immediately
  after: what you overrode, why the ordinary path could not be used, and what
  you checked to be sure it was safe.
- Never fake a sign-off, and never use an override to move work past a review
  that has not happened. Signing for someone else is the one thing that makes
  the whole record worthless.
- If you are overriding the same thing twice, the workflow is wrong. File that.
