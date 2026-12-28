# Onboarding

Read these in order. They are project-agnostic — they describe Switchyard, not
any particular project.

1. **[adversarial-collaborative-methodology.md](adversarial-collaborative-methodology.md)** — *why*.
   The principles the whole system rests on. Read the principles; its Roles and Phases
   sections predate the ticket board and are marked superseded.

2. **[switchyard-board-guide.md](switchyard-board-guide.md)** — *mechanics*. Stages,
   transitions, who may do what, how to read and write the board, `directorctl`, and the
   behaviours that surprise people. Its **Test evidence** section says what the implementer
   records and when Audit or the Director reruns a suite. Everyone reads this one.

3. **[switchyard-director-guide.md](switchyard-director-guide.md)** — *judgment*. Writing a
   ticket, review discipline, merge versus kick back, working with audit, routing and
   holds, escalation. Directors read this one, including **After routing, yield**: silence
   after routing is expected, the board reports progress, and the few reasons that justify
   one targeted pane or ticket check, and **Pausing all work**: drain, or stop now, and the
   one resume. It also includes **Host health the board depends
   on**: the journal, core-dump, SysRq and post-crash disk and repository checks the
   Director ensures and escalates.

4. **[switchyard-librarian-guide.md](switchyard-librarian-guide.md)** — *documentation
   review*, for projects that run the optional documentation gate. The Librarian reads it
   in full; Directors and implementers read its sections for them. It covers the surfaces
   the Librarian owns, finding stale or contradictory instructions, the no-change approval,
   what a documentation commit does to the exact candidate and its sign-offs, when to
   return a ticket, and what is never the Librarian's.

5. **[switchyard-researcher-guide.md](switchyard-researcher-guide.md)** — *research
   spikes*, for projects that run the optional research stage. The research role reads it
   in full; Directors and Audit read its sections for them. It covers the brief, doing the
   research and keeping its evidence, the two forms of finding, handing back a question
   that cannot be researched as written, and what is never the researcher's.

6. **[switchyard-plan-guide.md](switchyard-plan-guide.md)** — *the implementation plan*,
   for projects that run the optional plan gate. The plan owner (the designer, or the role
   the gate named) reads it in full; Audit reads its checklist, and Directors read how
   tickets are scoped from it. It covers the three levels, the `plan-index` block the board
   reads, what never goes in the plan, plan tickets, Audit's plan checklist, and adopting
   the gate on an existing project.

## Start here if you are new

For one specific task, the Switchyard source checkout's
`docs/documentation-map.md` is the human capability and upgrade index. The
compact `docs/llm-operations.md` tells an LLM which live or normative surface
to retrieve without repeating the whole manual. This copied packet remains the
source for board mechanics and role judgment.

Your board's address is already in your environment — you do not need to look it up:

```bash
echo "$TICKET_BOARD_URL"
curl -s "$TICKET_BOARD_URL/api/board"
```

When creating a project, `switchyard new` initializes an empty project path as a
git repository on the configured branch and creates the initial commit needed for
role worktrees. Existing repositories are left untouched. Use `--no-git-init`
only for a path that already has a repo with `HEAD`.

`switchyard new` also copies this onboarding packet into the new project at
`docs/onboarding/`, preserving a source-commit header in each copied file.
Existing files there are left untouched and reported as skipped.

`switchyard new` also decides this project's desktop access, and on a desktop it
does not ask for a file. It asks logind which account owns the active Wayland
session and offers a choice: screenshots and clipboard through that session (the
default), or headless. Choosing the desktop records that owner's approval once
for the host, so later projects are provisioned from it without asking; the
generated policy is scoped to this project and this tenant. `--headless` installs
without screenshots or clipboard and needs no compositor. When more than one
desktop is signed in, `switchyard new` asks which, with no default
(`--desktop-gui-user USER` answers it), and `--desktop-policy FILE` remains the
advanced import path. See Switchyard source checkout
`docs/desktop-access.md`.

During `switchyard new`, the default implementer roles are `main` and `ops`.
Conventional implementer role names are: `main` for core/domain implementation
and integration; `ops` for environment, services, tooling, and infrastructure;
`app` for application/UI work; `research` for investigation and design support;
and `perf` for measurement and performance work. Custom implementer role names
are allowed when the project needs different vocabulary. With two or more
persistent implementers (when ephemeral benches are off), `switchyard new` also
offers the optional Router role, which assigns
implementation work as one more low-cost model session. It is off unless you
choose it. The optional Detective judges what a test batch left over, as one more session that
runs only then; it is off too. `switchyard new` then offers the optional documentation gate, off by default:
decided by the Director at no extra cost, or by a Librarian as one more model session.

## Not onboarding, but nearby in the Switchyard source checkout

- Switchyard source checkout `docs/documentation-map.md` — which documents are maintained
  and normative, which are historical records, and which current guide owns each task.
- Switchyard source checkout `docs/llm-operations.md` — compact source-of-truth,
  authority, evidence, wait and failure-handling index for LLM roles.
- Switchyard source checkout `docs/ticket-board-service.md` — deploying and operating the board service.
- Switchyard source checkout `docs/team-launcher.md` — the launcher, panes, roles and first-run auth.
- Switchyard source checkout `docs/ticket-board-project-provisioning.md` — the current
  per-project board provisioning contract. The similarly named setup design is
  an unimplemented historical draft.
