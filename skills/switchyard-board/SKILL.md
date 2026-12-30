---
name: switchyard-board
description: Read and write this project's Switchyard ticket board safely from any agent CLI - inspect tickets read-only, read a whole ticket before acting, take only the transitions your role is entitled to, attach honest commit provenance, set blockers, and record review sign-offs. Use whenever a ticket is mentioned, assigned, reviewed, or advanced.
---

# Switchyard ticket board

The board is the coordination record for this project. Every claim about state,
ownership, and provenance lives there, not in chat.

For broader product operation, the Switchyard source checkout keeps the human
task index in `docs/documentation-map.md` and the compact cross-role retrieval
index in `docs/llm-operations.md`. They do not override this skill, the live
workflow or command help.

Nothing in this skill names a project, a port, a role, a stage, or a database.
All of that is per-project and is discovered at runtime. If you find yourself
typing a literal prefix or address, you are guessing.

**If `TICKET_BOARD_CALLER_ROLE` is `router`, load `switchyard-router` too,
and let it narrow this one:** Router reads its project's Router prompt from the
board, reads the one ticket it was told about, and makes one write -
`router-assign` or `router-return` - and nothing below gives it more.

**If it is `detective`, load `switchyard-detective` too, and let it narrow this
one:** it judges the one test batch it was handed.

**If `TICKET_BOARD_CALLER_ROLE` is `librarian`, load `switchyard-librarian`
too, and let it narrow this one:** the Librarian reads only the ticket it was
given and makes one of three documentation decisions; nothing below gives it
more. An implementer's ticket may pass through the Librarian's Documentation
stage after submission; if the Librarian signs off with a documentation commit,
that commit, with yours as its parent, is the ticket's candidate from then on.

## What the environment already tells you

Every Switchyard pane is launched with its board address and identity:

```bash
echo "$TICKET_BOARD_URL"            # HTTP root for reads
echo "$TICKET_BOARD_SOCKET"         # local write socket
echo "$TICKET_BOARD_CALLER_ROLE"    # the role you are acting as
echo "$TICKET_BOARD_TICKET_PREFIX"  # this project's ticket prefix
```

Use the variables. A pane can only reach its own project's board, which is what
keeps one project from writing to another's. `ticket-board-read` and
`ticket-board-write` are installed on `PATH` and default to these values, so you
rarely pass an address at all.

If `TICKET_BOARD_CALLER_ROLE` is empty you are not in a role pane. Find out who
you are before writing anything; do not assume a default.

Your pane also commits as your role: `git config --show-origin user.name` says
`command line`, and each commit you make names your role. Do not set
`user.name` or `user.email` with `git config`. Every worktree of a repository
shares that repository's config, so a name set there becomes every other
worker's name outside its pane.

## Reading

Reads are HTTP GET. They never register you, notify anyone, or change state.

```bash
ticket-board-read ticket "$TICKET_BOARD_TICKET_PREFIX-123"   # one full ticket
ticket-board-read ticket "$TICKET_BOARD_TICKET_PREFIX-123" --json
ticket-board-read comments "$TICKET_BOARD_TICKET_PREFIX-123"
ticket-board-read queue "$TICKET_BOARD_CALLER_ROLE"          # your active work
ticket-board-read board [--all]                              # every stage
ticket-board-read blockers "$TICKET_BOARD_TICKET_PREFIX-123"
ticket-board-read director                                   # needs director attention
```

`--json` works on all of them, and `curl -s "$TICKET_BOARD_URL/api/tickets/<id>"`
returns the same document if you would rather parse it directly.

**Never comment to have a look.** A comment is a real write: it is attributed to
you, it is permanent, and it notifies the assignee. Reading is free; peeking by
commenting is not.

**Read the whole ticket before you act on it.** Not the title, not the
notification line that woke you. The body, the `implementation` field, the
blockers, the flags, and every comment - the comments are usually where the
decision that changes your approach is recorded. A notification is a pointer to
the ticket, never a substitute for it.

## Which moves are legal for you

Do not memorise a stage sequence. The board publishes, per ticket, exactly which
operations exist right now:

```bash
ticket-board-read ticket "$TICKET_BOARD_TICKET_PREFIX-123" --json \
  | python3 -c 'import json,sys
t = json.load(sys.stdin)
for a in t["workflow_actions"]:
    print(a["action"], "->", a["to"], "| actors:", ",".join(a["actors"]),
          "| commit" if a["require_commit"] else "",
          "| reason" if a["require_reason"] else "",
          "| owner-scoped" if a["owner_scoped"] else "")'
```

An action is yours to take when `TICKET_BOARD_CALLER_ROLE` appears in its
`actors`, and - when `owner_scoped` is true - when the ticket is assigned to you.
Anything else belongs to another role.

Permissions are enforced in the database. A refusal naming a constraint is the
system working correctly; read the message and change your plan, do not look for
a way around it. In particular, do not re-run a refused write with a different
`--caller-role`: acting as a role you are not is impersonation, it is recorded
under that role's name, and it corrupts the one record everyone else trusts.
`--caller-role` exists to be explicit about the role you already are.

## Writing

```bash
ticket-board-write <action> "$TICKET_BOARD_TICKET_PREFIX-123" [options]
ticket-board-write workflow-action "$TICKET_BOARD_TICKET_PREFIX-123" <action>
```

The subcommand is the action name with dashes. `ticket-board-write --help` lists
what this board actually supports; `<action> --help` gives its required options.
Prefer that over remembering a command you saw once - operations are per-project
and they change.

Give every free-text option - `--text`, `--reason`, `--body`, `--blocked-reason`
and the rest - through a quoted heredoc on standard input, or a file, so
backticks, `$` and quotes in the text stay inert:

```bash
ticket-board-write add-comment "$TICKET_BOARD_TICKET_PREFIX-123" --text - <<'EOF'
Body with `backticks` and $variables, safely literal.
EOF
ticket-board-write request-dependency "$TICKET_BOARD_TICKET_PREFIX-123" --role ops --reason-file reason.md
```

Never put prose inside double quotes. There the shell runs backticks and
`$(...)` as commands before the board sees the text, and Markdown backticks
around a command become that command running in your pane. Every role's pane has
a pre-tool guard that refuses such a command before it runs, and says so; take
the refusal at its word and resend through a heredoc. Single quotes break on an
apostrophe. For a file example below, write the reason into PATH first; its bytes
are read as data. For standard input, use a quoted heredoc.

## Commit provenance

An action whose `require_commit` is true takes a real commit hash, and the hash is
resolved by running git in your **current working directory**. Run the submission
from the checkout that holds the commit - for a ticket whose code lives in another
repository, that is that repository's checkout, not the pane's default directory.

```bash
git rev-parse HEAD
git merge-base --is-ancestor <commit> origin/main   # is it actually on main yet?
```

A `commit_hash` recorded on a ticket is a claim, not proof. Verify ancestry before
you rely on someone else's.

**Never borrow a hash.** Pointing the commit field at unrelated work is worse than
leaving it empty: it resolves, it looks authoritative, and it sends a reviewer into
somebody else's diff.

When work is genuinely finished and produced no commit - a spike whose deliverable
is the finding, an investigation that concluded "not reproduced", a decision
recorded on the ticket - use the no-commit submission the board offers
(`allow_no_code` in `workflow_actions`, typically
`submit-to-audit-without-commit`) and give a real `--reason`. The reason is posted
as an attributed comment and reviewed like any other submission. If instead the ask
itself needs rethinking, hand it back rather than submitting nothing.

## Blockers and waiting

A ticket that cannot proceed stays in its own stage with its own assignee. Do not
move it to backlog; that reads as abandoned.

```bash
ticket-board-write request-dependency <id> --role <role> --reason-file PATH
ticket-board-write set-blockers <id> --blocked-by <other-ticket-id> --blocked-reason-file PATH
ticket-board-write set-blocked-reason <id> --blocked-reason-file PATH   # or --clear
ticket-board-write request-blocker-review <id> --ref <standing external blocker> --reason-file PATH
ticket-board-write await-role <id> --role <role>
ticket-board-write clear-awaiting-role <id>
```

**Saying you are blocked is not the same as recording it.** A comment explaining
that you need something from another role leaves the board thinking the work is
yours and moving: the ticket stays in your stage with your name on it, nobody is
told, and it sits there. Use `request-dependency` - it writes your reason as the
comment you would have written AND sets the durable wait, in one action, so the
half that matters cannot be the half you forget. It does not reassign anything,
because the work is still yours; it is waiting.

**A comment from the role you asked answers you.** Once it has been told of the
wait, its comment on the ticket stops its reminders, and the ticket's owner, or the Director in a stage of the Director's or the User's,
is told once who answered. Read its comments, from the first one on, then act, or end the wait with
`clear-awaiting-role`. A Librarian's comment ends the wait by itself. Any other
role's leaves it standing - "I will look tomorrow" is a comment too - and the
Director hears of it 30 minutes after that role's last comment. To ask that role
again after its answer, use `request-dependency` again. On a ticket still queued behind your active one, you are told when it becomes your active ticket, not before.

**When you are the one asked** about a ticket you do not own, and a comment is
all you can give, comment on it: that is what stops the reminders. Clear the
wait yourself only if nothing more is owed.

`blocked_by` is for a dependency you can point at a ticket: one on this board
(`PREFIX-N`), work on another board (`project:PREFIX-N`), or a person whose
step has no ticket (`operator:<name>`). Only the director sets blockers. An external blocker never
clears by itself - the director releases it explicitly once the thing you need
is really there - and while it stands it silences your reminders and refuses
your submission, so you are not asked to act on work that cannot move. If you
are waiting on another board's work or on a person, ask the director once
(`request-dependency`) to record that blocker rather than re-opening the same
dependency; you are told once when it is released, with the result. While a person's blocker
stands, a User comment on your ticket goes to the director, not to you: the release is what
tells you. If the director kept the blocker while you finished work it waited on, and that work
is now done and recorded, ask for the review once:
`request-blocker-review <id> --ref operator:<name> --reason-file PATH`.
It tells the director, names the blocker and gives your reason, and releases nothing. The same
request again changes nothing. A new one waits until the director answers: a comment, the
release, or the blocker recorded again. `await-role` is the bare
wait without a reason - prefer `request-dependency`, which is that plus the
sentence the awaited role needs. Either way the wait clears when the awaited
role *acts*, not when they reply - except a Librarian, whose comment ends it
(above).

**Keep the explanation current yourself.** The ticket's `blocked_reason` says why
the work cannot proceed. While you own the ticket in an implementation stage,
set, replace or clear it with `set-blocked-reason`, from your own pane, as you
find, refine or resolve the reason, rather than leaving the director to rewrite
it. It is text and nothing more: it records no wait and ends none, sets or
removes no blocker, and moves nothing. Ask for the dependency with
`request-dependency`, and finish the stage with its declared transition; prose
never stands in for either. While a blocker stands you can revise its
explanation, not empty it. Each change goes in the ticket's field audit under
your role and runtime.

**The User is never a dependency.** `request-dependency` and `await-role` refuse
the User: work reaches the User in User Review, after every gate it owes. Finish
your stage through its declared transition, with the steps the User needs on the
ticket. Work only a person outside the board can do is an `operator:<name>`
blocker, which the director sets.

**If you finish, transition.** A comment saying the work is done leaves the
ticket exactly where it was. When the work produced no commit, the no-code
submission is the action that ends your turn - see `allow_no_code` in
`workflow_actions`. The board will eventually tell the director that an active
ticket's owner went quiet without advancing it, which is a backstop and not a
workflow: it means somebody has to come and find out what you meant. Your own
submission is owner-scoped, so nobody else can take it for you - a director can
only recover the ticket to its next required gate, and that is a repair, not the
path.

## Reporting to another project's board

`ticket-board-write file-report` creates a ticket on **another project's** board. Use it
only for a Switchyard platform defect, suspected or confirmed, or a deliberate escalation
to that project; your own project's work goes on your own board with `create-ticket`. It is
two steps, every time: the command alone is a preview that files nothing and prints both
projects, the report and a digest; only the same command with `--submit-upstream --expect
<digest>` files it, and only if nothing changed since the preview. No configured token, URL
or flag is standing permission. The filing role confirms each report itself, with the digest from its
own preview, and does not ask the User first. Report a suspected platform defect as soon as
you have the evidence, and mark what is only suspected. Keep anything private, any secret,
and anything that belongs on your own board out of the report.

A report your project filed can be followed up the same way, in two steps:
`ticket-board-write report-follow-up --ticket <ID> --kind comment|correction|withdrawal_request|supersession
--text-file -` previews, and `--submit-upstream --expect <digest>` sends exactly that. It
adds one comment attributed `reporter:<your project>` and tells the upstream Director; it
changes nothing else. A withdrawal or supersession is a request for that Director, not a
change. Only your own project's reports, read from your credential, never an argument.

A project may have report **ancestors** (its report parent, that parent's parent, and so
on), declared by root and listed by `ticket-board-read report-ancestors`: names, ticket
prefixes, whether each board answered as itself, and whether you hold a usable credential
for it. Without `--to`, `file-report` files to the immediate parent, as always. Name one
ancestor with `--to <project>`; use `--to all` only when the same report genuinely
concerns each of them, never just because they exist. One preview names every destination
and how many tickets it creates, and one digest confirms the whole set. If one board takes
it and another fails, the result says which, and the same command with the same `--expect`
files only where it is missing; a board that took it answers with its ticket. Follow up
those tickets with `report-follow-up --group <rg> --to all|<project>`, the same way.

## A ticket that is not yours

When a project runs a Router, an implementer can be handed work that belongs to
another implementation specialty, or that needs a Director decision before
anyone builds it. Do not start it because misroutes are rare. Hand it back:

```bash
ticket-board-write implementer-kick-back <id> --reason-file PATH
```

It goes to the Director's triage, never back through Router, and the board
records it as a Router misroute. You do not choose who gets it next or change
anything else about it; the reason is what the Director reads. It is listed in
the ticket's `workflow_actions` where the workflow declares it.

## Background commands

A command you leave running under your pane can hold back your next ticket: the
board does not type into a pane whose children are still working. (The Director's pane is the
exception for a finished turn's commands; see the Director guide.) There are three narrow
exceptions once your turn is over (trusted idle hook) and your composer is empty:
- For implementers, a ticket sent back to you (a kick-back) that is now your active ticket and has
  not yet been handed over in this stage is delivered anyway if every running command under your
  pane belongs to another ticket of yours (by its lease or worktree), leaving the pane on its
  current model so the running command is not disturbed. Nothing is stopped — the notice names each
  running command and its ticket, says not to work in its worktree, and notes that its run
  continues and can be submitted once that ticket is active again. If you start a run for a ticket
  that is not your active ticket (for example in a clean clone), pass `--ticket <ID>` to
  `switchyard-bounded` or start it from that ticket's worktree; otherwise its lease is filed under
  your active ticket and holds that active ticket's kick-back.
- For an implementer, or a reviewer outside Documentation and Inspection, holding a handed-over ticket: the notice that batch testing turned on or off, or (implementers only) that the command picking or running your ticket's suites changed, is delivered past a
  running background command so the rule reaches you before a full suite finishes.
- For implementers, the hand-off of your active ticket, when every command a finished turn left under your pane runs for another ticket of yours, waits at most 15 minutes and is then delivered, without changing the pane's model or touching the command.

Other hand-offs, later notices after a kick-back was handed over (such as unblocking),
commands of the returned ticket itself (for kick-backs), and commands whose ticket is not known
still hold your pane. Give every background command an end, and finish it before you move the
ticket on.

- **Wait on the exact process you started, never on a search.** A loop like
  `while pgrep -f "sweep.sh my-worktree"; do sleep 20; done` carries that
  pattern in its own command line, so it always finds itself and never ends.
  One ran for eighteen hours and held the next ticket back the whole time.
- **Always set a deadline, and stop only what you started when it passes.**
  Check that it really stopped.
- **Run tests, mutation plans and comparisons through `switchyard-bounded`.**
  `switchyard-bounded --deadline 20m -- <command>` stops the command's own
  process group at the deadline (SIGINT, then SIGTERM, then SIGKILL) and exits
  124, never 0; `--run NAME --total 45m` gives a run of commands one shared
  budget. A command that may legitimately run longer than 60 minutes (or the
  project's workflow `--lease` limit) and must not be stopped declares it:
  `--expect 2h`. If a command is only waiting in a project's own turn queue
  for a shared resource, wrap the wait with `switchyard-bounded --wait -- <wait-cmd>`
  so the waiting time does not count against the lease or per-ticket test time.
  An output that is not a terminal
  (a file or a pipe) passes through byte for byte and whole. A terminal's is
  cut at 1 MiB, head and tail; the cut is named on stderr, and a command that
  exited 0 then exits 123. Redirect to a file to keep everything. When the
  command elevates (pkexec, sudo), redirect to a file, not a pipe: a
  descendant running as another user can outlive the wrapper and hold a
  pipe's reader open, while a file never waits. A wrapper killed outright takes its command's process group with it; a descendant that left the group does not go.
- **Declare what a long run's own guards allow, so a healthy one never pages
  the director.** `tests/sweep.py` declares its own budget, scaled to its
  suites, `--jobs` and `--timeout`, so run it as it is. Run a mutation plan
  under `switchyard-bounded --mutants N --clean DUR -- <driver>`: N mutants, each
  up to ten times the clean run you measured, with a minute's floor. Nothing is
  stopped at that budget; the director hears only of a run that outlives it.
- **The Director hears of a long command, not you.** Any command under your
  pane still running after 60 minutes (the built-in default, or the project's
  workflow `--lease` limit), or past the budget it declared, is
  reported to the director once, with your ticket, its pid and how to inspect,
  extend or interrupt it. Nothing is stopped for you. If the director
  interrupts it, you are told who and why; take that as a failed run.
- **Shut down VMs and long-lived services before you submit the ticket that
  started them.** A VM, a database or a server started for a comparison has no
  deadline of its own. Stop it cleanly once its results are in (a VM's own
  `poweroff`), and check it is gone. Two VMs left from finished work once ran
  overnight under a pane, 8 CPUs and 16 GiB each.
- **Start long-lived work from the ticket's worktree**, name a path in it in
  the command, or pass `--ticket <ID>` to `switchyard-bounded`, so the board
  can tell whose it is (especially when your role holds several tickets at
  once). For a reviewer with several reviews, declaring `--ticket <ID>` (or
  posting a comment on the ticket) is what keeps that review from being moved
  to another reviewer by the review balancer.

```bash
long-command & pid=$!                      # the one process to wait for
deadline=$((SECONDS + 1800))               # always a deadline
while kill -0 "$pid" 2>/dev/null && [ "$SECONDS" -lt "$deadline" ]; do sleep 20; done
if kill -0 "$pid" 2>/dev/null; then        # past it: stop only that process
  kill -TERM "$pid"; sleep 5
  kill -0 "$pid" 2>/dev/null && echo "still running: $pid" >&2
fi
```

Your CLI's own background-task tools work too, if they tell you when the
command exits. When your next ticket is handed over, the board tells the
director once about anything an earlier ticket left running under your pane,
with its pid and, when its worktree says, its ticket; it stops nothing itself.
Work for a ticket you still own, and a run under `timeout` that has not reached
its deadline, is left out.

**Do not poll to watch progress.** A loop that keeps re-reading an unchanged
ticket, the board, or another role's pane spends your model quota and tells you
nothing the board will not. The board notifies you when a ticket moves, when a
handoff names you, and when a stall needs you. Wait for that. When you genuinely
must check again, name what you are waiting for, set a deadline and a stop rule,
check the one thing concerned, and stop.

## Files another role must read

Your CLI's scratchpad, and anything else under `/tmp`, is yours alone and does not
last: a restart empties it, and a finished ticket's scratchpad is removed. Put what
another role must read (a probe, a log, a screenshot, a script to rerun) in the
ticket itself, in the commit, or in a folder of the ticket's own under your home
directory, and name its full path on the ticket.

## Review sign-offs

Review stages are gates, not implementation stages. A reviewer signs off or kicks
back with a reason, and does not take the work over or reassign it. Kick-backs
require a reason for the same purpose the commit hash serves: the next person has
to be able to reconstruct the decision from the ticket alone.

Sign off on what you actually verified. Say what you ran yourself, with what it
printed, and what you reused, with the commit and tree it covers. A bare "tests
pass" with no commit, commands or output is a claim, not evidence.

### Complexity calibration on Audit verdicts

When Audit signs off (`audit-sign-off`) or kicks back (`audit-kick-back`), pass
`--needed-complexity 1|2|3` (and optionally `--needed-complexity-reason-file PATH`
for a concise one-line calibration reason) to record the reasoning level the ticket
actually needed (1 = straightforward/mechanical, 2 = moderate design/cross-module,
3 = hard/subtle reasoning; based on reasoning demand, not diff size). Record it
for unrated tickets too, so complexity calibrates both ways rather than only
ratcheting up. That verdict and one-line reason feed the searchable complexity
catalog (`ticket-board-read complexity-catalog`), from which the board attaches
up to 5 similar past cases to Router's hand-off.

On `audit-kick-back` only, when the kick-back is due to insufficient reasoning
(not missing tests or scope), you may also raise the ticket's complexity by +1
(maximum 3) with `--raise-complexity --raise-complexity-reason-file PATH`.
Raising on `audit-sign-off` or on a ticket already at level 3 is refused
atomically without moving the ticket. Reviewers keep their own model and effort
and are never driven by complexity.

### Review measurements on every Audit verdict

`audit-sign-off`, `audit-kick-back` and `audit-documentation-kick-back` each need
two short answers. The verdict is refused without them, and nothing moves:

- `--problems N`: how many problems you found that must be fixed, `0` for none.
  Count what the reason asks for. A parent that main has left behind is not a
  problem: a kick-back that only asks for a rebase is `0`, and counts against nobody.
- `--review-effort less|normal|more`: how much effort this review took, compared
  with what is usual for a ticket of the same complexity level.

They measure how much review tickets need. They are not in the ticket, and they do
not replace the reason or the evidence.

### A candidate whose parent main has left behind

Where the project runs the Publisher, review the candidate on the parent it has.
Do not kick it back because main moved on: the Publisher puts the approved commit
on the new main itself, with the same author, message and patch-id, and the
sign-offs stand. Kick back for the parent only where the Publisher would have to
return the work anyway, and say which it is: main changed one of its files since;
it and main both touch database migrations; it does not apply there without a
conflict; its parent was never a tip of public main; or it is several commits,
other than a documentation pair the board recorded. The board guide's Audit
section has the commands. An implementer does not rebase a submitted candidate
just because main moved.

### Test evidence: reuse what is exact, rerun for a reason

The implementer runs the suites the ticket touches and records them on the
ticket: the candidate commit and tree, the base, the commands or suite manifest,
the environment and tool versions the result depends on, the outcomes, and where
each red suite fails on the base and on the candidate. Use the project's own
picker where it has one (in Switchyard's checkout,
`python3 tests/sweep.py --affected --against HEAD^`, which takes the suites that
name what changed and the guards, and leaves those that only open it to the next
batch); only without one, choose
by hand: the suites you changed, those that name or import a changed file, the
direct callers' suites and the guards that scan the whole tree. Where the
project tests in batches (the hand-off says so, or a notice when the Director changes it while you hold the ticket), no ticket runs the whole
suite, unless the Director asked for `full` on it (below): main is tested whole
once per batch of tickets, by the project's own program where it declares one,
else by the Director.
Run tests through `switchyard-bounded` or the project's sweep tool, so the board
can count the ticket's test time; past 60 minutes (the built-in default, or the
project's workflow `--test-time` limit) it tells the Director once.

If the Director set the ticket's test tier (`partial` or `full`, under Flags;
`test_tier` in `--json`; also said in your hand-off), the implementer runs at
least that tier and says which one ran. A reviewer checks that the recorded run
covers it (a run short of the tier is incomplete evidence) and says in its
sign-off what it ran and what it reused. It is the Director's instruction; the
board does not enforce it. The tier also sets how wide a reviewer's own mutation
run may go: `partial`, or no tier, keeps it to what the ticket changed (below);
`full` lets the reviewer run the wider plan.

A reviewer (Audit, or the director at final sign-off) does not rerun that
complete suite merely because the ticket entered their stage. The default is:

1. Verify the evidence applies: same commit, tree, base and relevant
   environment; the run was complete, bounded and finished; red suites were
   compared with the base.
2. Read the affected code and tests.
3. Run focused checks chosen from the risk you see: the tests that answer a
   concrete review question, a mutant of your own, the boundary the change
   touches. Reuse the exact evidence for the rest.
4. Code the served board or listener loads: run the release smoke on the
   candidate before you sign (`git archive <candidate> scripts examples | tar
   -x -C <dir>`, then `python3 -I -B scripts/release_smoke.py --release <dir>
   --project <any name>`). Repository-root suites import `scripts.ticket_board`
   and are not evidence for it. NOT READY is a kick-back.
5. A ticket that changes installation, upgrades, project provisioning or a
   database migration, or a risk you name that only an installed host would
   show: also install the candidate in a disposable VM and use it as production
   does. For other served code the release smoke is enough, since main is
   installed in a VM once per batch of tickets. From a checkout that holds the
   candidate: `tests/vm_kit/vm_kit.py check
   --commit <candidate> --keep-logs <dir>`. It runs the real `./install`, a
   tenant from `switchyard new`, the real board and listener, a dry run from
   the Director's pane and a listener delivery, then powers the VM off. Run
   each further affected `--dry-run` in a VM of your own (`boot`, `install`,
   `tenant`, `run --role <slug>/director -- <command>`, `deliveries`, then
   `down`). Record what ran and what it printed. A failure is a kick-back.

Rerun when something could make the result differ, and only the area it
concerns where that is enough:
- the commit, tree or base changed: a non-mechanical rebase, a merge, or a
  documentation commit touching something a test or program reads;
- dependencies, toolchain, database or schema, generated artifacts,
  permissions, platform or runtime configuration changed;
- the run was incomplete, unbounded, interrupted, ambiguous, missing exact
  commands or results, or not tied to the candidate;
- baseline and candidate failures were not compared;
- review found an untested risk, a mutation survivor, a security boundary,
  suspected flakiness, or a contradiction in the evidence;
- an acceptance property cannot be established from the evidence, or the
  project or ticket requires the run.

Before starting a complete-suite rerun on an unchanged candidate, record that
reason in a short ticket comment. Not a reason by itself: a new stage, wanting
your own copy of an exact result, elapsed time with nothing changed, or caution
that names nothing that could differ. This changes no authority, transition or
test requirement, and it is not blind trust: read the source and act on any
failing or contradictory evidence. The onboarding board guide's "Test evidence"
section has worked examples: unchanged candidates, rebases, Librarian commits,
migration or runtime changes, flaky tests, baseline-equivalent failures and
security findings.

### Mutation testing: mutate what the ticket changed

- **Mutants go on the change.** Put them on the lines and behaviours the
  candidate adds or changes, chosen from the risk you see, and run them against
  the tests covering that area: the ticket's own suites and the suites that
  exercise the changed modules. Never run them against the whole corpus.
- **A few semantic mutants beat hundreds of syntactic ones.** On an ordinary
  ticket your own mutation work is a handful of mutants, each answering a
  review question. Reuse the implementer's recorded mutants rather than
  regenerating them; yours are the ones nobody tried.
- **Scope, not time.** This limits what the mutants target, not how long the
  run takes: a long run is fine when the scoped area needs it. Bound it as
  above, declaring a long one with `--expect`.
- **A whole-corpus run is the exception:** the ticket's test tier is `full`,
  the project asks for one, or it is a milestone-boundary test-integrity pass.
- **A survivor is a finding**, whatever the run's size.

Audit's kick-back returns the work to its substantive origin: the implementer
or designer who produced it, never the Librarian whose documentation commit
sits on top of it. It is the default, and the only return for any finding that
is not documentation-only: code, tests, configuration, executable examples,
embedded CLI help, security, or a mix. Where the project runs the
documentation gate, `audit-documentation-kick-back` returns a
documentation-only finding to the Documentation owner the ticket passed, on the
candidate Audit reviewed. Audit chooses between them; the board never guesses.
The ticket's `audit_return` says where each goes. When the board does not know,
that return is refused and moves nothing: for the kick-back, ask the director
with `request-dependency`, and kick back once the return is recorded.

### An attempt that is not worth repairing

Where the work misses the point, or is broken throughout, do not list what to
repair. Have it done again, instead of a kick-back:

```bash
ticket-board-write restart-attempt <id> --reason-file PATH --problems N --review-effort less|normal|more
```

It is never for a list of findings, however long: work that could be repaired goes
back with `audit-kick-back`. Say in the reason what is wrong with the attempt as a
whole, because the new session reads it before it starts. The ticket goes back to its
implementer, who begins again from main in a new session on a stronger model and need
not use anything of the old attempt; its commit stays reachable. A second time, or
where there is no stronger model, the ticket goes to the director. The command is
Audit's, on a ticket it holds, and the director's.

If it was your attempt, stop working on it. The board refuses to take it in, and
hands you the ticket anew when your turn has ended.

## When you are told to act

1. Read the whole ticket.
2. Confirm the action you intend is in `workflow_actions` for your role.
3. Do the work.
4. Record what you did in the ticket - the implementation field or a comment - so
   the next role does not have to reconstruct it.
5. Take the transition yourself. Nobody submits your work forward for you.

Never announce a transition you have not performed, and never perform one on
another role's behalf.

## More detail

This skill is the operating manual for the board tools. The project's own
onboarding packet (`docs/onboarding/` in the project directory) carries the full
mechanics: stage table, per-role permissions, `directorctl`, and the conventions
that surprise people. Read it when you need the *why*, or when an operation here
does not match what this board offers.
