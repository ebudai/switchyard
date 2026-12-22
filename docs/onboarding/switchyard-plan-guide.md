# Switchyard Plan Guide

The onboarding document for the **plan gate**: how a project's implementation
plan is written, changed, reviewed and used. Read it if you own the plan (a
dedicated **Planner**, the project's designer, or the role `switchyard plan-gate`
named), if you are Audit reviewing a plan ticket, or if you are the Director
scoping work from the plan.

It is project-agnostic. Examples use `PGU-123`; your project has its own prefix.

---

## Why the gate exists

A plan that the Director edits while scoping each ticket decays: it grows without
bound, its near-term detail swallows the later milestones, and it fills with
status, findings and rulings until it is a log. Nobody reviews the whole of it.
The plan gate gives the plan one owner, one way to change it, and a review of the
whole document every time it changes.

## The three levels

1. **Milestone.** A coherent, shippable step, with a stable ID (`M1`, `M2`, ...).
2. **Deliverable.** A testable unit of work inside a milestone, with a stable ID
   (`D1.1`, `D1.2`, ...). Every deliverable states:
   - its **acceptance criteria**, concrete enough to test;
   - its **dependencies** (other deliverables, external facts);
   - its **owner specialty** (which kind of implementer takes it).
3. **Ticket.** The board's, not the plan's. The Director creates tickets from a
   deliverable; each names the deliverable it serves.

Only the **current and the next milestone** are detailed. Later milestones are
listed with their intent, in a sentence or two, and detailed when they become
next.

## The index

The board reads one thing from the plan: its index, a single fenced block tagged
`plan-index`, holding JSON. It lists every milestone in order, whether it is
detailed, and its deliverables:

````markdown
```plan-index
{"milestones": [
  {"id": "M1", "title": "Ingest", "detailed": true,
   "deliverables": [{"id": "D1.1", "title": "Reader"}, {"id": "D1.2", "title": "Indexer"}]},
  {"id": "M2", "title": "Query", "detailed": false,
   "deliverables": [{"id": "D2.1", "title": "Search"}]}
]}
```
````

The rules, which the board enforces when a plan ticket is submitted:
- exactly one `plan-index` block;
- every ID is unique and stable (letters, digits, dots, dashes; 32 characters at
  most). Never renumber; a removed deliverable's ID is not reused;
- each milestone has exactly `id`, `title`, `detailed` and `deliverables`, and
  each deliverable exactly `id` and `title`. There is no field for status,
  progress, dates or rulings;
- a detailed milestone lists at least one deliverable.

The prose around the index carries each deliverable's acceptance criteria,
dependencies and owner specialty. The board reads the index at the **approved
commit**, the commit the last plan ticket was closed on, and nowhere else.

## What never goes in the plan

- **Status or progress.** The board has it: a deliverable's tickets and their
  states.
- **History.** Git has it.
- **Rulings and decisions.** They go to the decision log
  (`docs/decision-log.md` unless the project chose another), with their date.
- **Follow-ups, fixes and findings.** They are backlog tickets, not packets
  added to the plan.

## Plan tickets: the only way the plan changes

A plan ticket carries the `plan_change` gate. The Director creates one
(`ticket-board-write create-ticket --plan`, or `plan-ticket <id>`), or a scope
change opens one for you. A plan ticket needs no deliverable and is not unplanned: it
changes the plan itself. Marking it turns on its Audit and User sign-off gates. You work
it in Implementation like any ticket:

- its candidate changes the plan file and, where a ruling belongs on record, the
  decision log, and nothing else. The board refuses any other change, and a
  plan whose index is missing or malformed;
- Audit reviews the **whole plan** against the checklist below;
- the User approves it in User Review (after the Director's DAT, where the project
  runs it). The board refuses to close a plan ticket the User did not accept, or
  one Audit did not sign off where the project runs Audit;
- the Director signs it off and closes it. The commit it is closed on becomes
  the approved plan.

**Re-plan at milestone boundaries.** When every ticket of a milestone's
deliverables is Done or cancelled, you and the Director are told once that a
re-plan is due. Detail the next milestone then, and list the one after it. Until
the next milestone is detailed, tickets for its deliverables are refused
Implementation.

**The plan on the board page.** **Plan**, beside the board's Show switches,
shows the approved plan as the board reads it: its commit and file, each
milestone (marked when it is not detailed yet, or due a re-plan), its
deliverables with their tickets counted by stage, and the unplanned tickets
apart. Each ticket's view says the deliverable it serves.

## Audit's plan checklist

Audit reviews a plan ticket's candidate as a whole document, not as a diff.
Refuse it unless:

- [ ] every deliverable is testable and has acceptance criteria;
- [ ] every deliverable's dependencies are stated;
- [ ] every deliverable belongs to a milestone, and the index matches the prose;
- [ ] the next milestone is detailed before the current one closes;
- [ ] there is no history, status or ruling in the plan (rulings are in the
      decision log);
- [ ] it is within the size limit (1,500 lines unless the project chose another).
      The board flags a plan over the limit on any candidate, whether or not the
      candidate changes the plan, a plan ticket's included, once per ticket and
      commit.

## Adopting the plan gate on an existing project

Do not rewrite an existing plan in place. At a milestone boundary of the
project's choosing:

1. Freeze the old plan as an archive (for example
   `docs/archive/implementation-plan-2026-11.md`), unchanged. It is history.
2. Turn the gate on: `switchyard plan-gate <project> enable --owner planner
   --runtime <cli>` for a dedicated Planner (recommended, and required when
   ephemeral benches are enabled), `--owner designer` for an existing designer,
   or `--runtime <cli>` for a new Designer.
3. The Director creates the first plan ticket (`ticket-board-write create-ticket
   --plan`) and routes it to the plan owner, who writes a new plan for the
   **remaining work only**, in the three levels, with its index. Rulings the old
   plan carried move to the decision log.
4. Until that plan ticket is closed there is no approved plan, so no deliverable
   can be named: a ticket routed into Implementation meanwhile is marked unplanned
   with a reason. Tickets already in Implementation, and work a review, the
   Publisher or the User's feedback sends back there, are not checked: only the
   Director's route into Implementation is.
5. Once that plan ticket is closed, the Director names a deliverable, or
   `unplanned` with a reason, on each open ticket before routing it.

## Moving the plan from an implementer to a Planner

A project whose plan is currently owned by an implementer (or the designer) can
hand plan ownership to a dedicated **Planner** without losing its approved plan
or any ticket's deliverable record:

1. Finish, close, or cancel any open plan ticket (`disable` is refused while a
   plan ticket is open).
2. Disable the plan gate from the Director's pane:
   `switchyard plan-gate <project> disable`.
   The approved plan index history and every ticket's deliverable stay in the
   database.
3. Re-enable the plan gate with a Planner:
   `switchyard plan-gate <project> enable --owner planner --runtime <cli>`
   (pass `--model`, `--effort`, `--plan-file`, `--decision-log`, or `--max-lines`
   as needed; pass any non-default plan file, decision log, or size limit again
   because `disable` cleared the policy). The same operation is available
   directly as `ticket-board-workflow enable-plan-gate --owner planner --runtime <cli>`.
4. Have an operator record the new `planner` role in root's workflow record
   (`pkexec switchyard adopt-workflow <project> --add-role planner`), then
   relaunch the project window (or attach with `switchyard attach <project> planner`)
   so the Planner session starts.

The Planner is scoped to `plan_change` tickets (so Router sends it plan tickets
only) and is left alone by ephemeral benches. On a bench board, route plan
tickets directly to the Planner -- never `admit` them to the pull bench, or a
bench worker can claim them. Turning the plan gate off again retires the Planner
(`active: false`, kept for ticket attribution).
