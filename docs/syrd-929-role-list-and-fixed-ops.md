# SYRD-929: roles of one's own as a list, and ops in every new project

## What the User hit

Making a new tenant, at "Implementer roles", the User chose `c` and typed `gameplay,graphics,generalist,ops`, then the
same with spaces. Every name was valid, and both were refused with the role pattern
(`implementer role must match ^[a-z][a-z0-9_-]{0,63}$`). The custom entry took exactly one value and validated the
whole line as one name. Each try used one of the five attempts, so a few rounds cancel `switchyard new`.

The User then asked for ops to come off the list: "every project gets one, like the director".

## The custom entry of a multi-select takes a list (`terminal_select`)

- **One or more names.** `select_many`'s custom entry (`_custom_values`) asks
  `Your roles (one or more names, separated by commas or spaces):`, the field's custom title followed by how to type the
  names. The line is split on commas and whitespace, as the numbered line is, and each name is taken on its own:
  - A name that is a listed choice (compared case-insensitively) selects that choice, once. It is not validated as a
    custom value, so a listed choice is never refused or added twice.
  - Any other name goes through the field's validator. A refusal is printed for that name, and the valid names on the
    same line are kept.
  - A line with no valid name, or an empty line, asks again. Five such answers end the question, as before.
- **The confirmation** lists the whole selection and says what comes next:
  `the selection is now gameplay, graphics, generalist, ops. Enter keeps it; 'c' adds more names; numbers from the list
  are added to it and finish the question`. Numbers still finish the question, as before; the message now says so.
- **Attempts.** Only an answer that adds nothing counts against the five: a refused or unmatched answer, an empty
  answer with nothing selected, or a custom entry whose names were all selected already. Adding names used to cost an
  attempt each, so a sixth role of one's own cancelled the question. An entry that adds nothing still counts, so a
  script that repeats itself still ends.
- **`select_one` is unchanged.** Its custom entry still takes one exact value (`… (exact value):`) and validates the
  whole line.

## Ops is a fixed role in `switchyard new` (`role_plan_prompt`)

- `NEW_PROJECT_CONVENTIONAL_IMPLEMENTER_ROLES` drops ops, and `NEW_PROJECT_DEFAULT_IMPLEMENTER_ROLES` is `("main",)`.
- The question is "Other implementer roles", described as "ops and the Director are always included; choose any
  others". Its custom title is "Your roles".
- After the picker, the role plan appends ops to the chosen implementers, once. An ops the User also typed as a name of
  their own is dropped silently in favour of the fixed one. So the defaults give director + main + ops, and only
  `gameplay,graphics` gives director + gameplay + graphics + ops.
- Ops is otherwise an implementer like any other. It is asked its runtime (Codex by default), model and effort, and it
  is passed with the others to the Router, documentation-gate, research-stage and plan-gate questions. The Router
  counts it among the implementers it can assign to, and the research stage and the plan gate offer it as an owner. Its worktree, pane and board registration come from the same plan as every implementer's. Because every
  plan now has at least two implementers (one chosen, plus ops), the Router question is asked where a one-implementer
  plan used to skip it, unless the User names ops alone.
- **A name that is not a role** is refused by the field in words, naming it:
  `'Gameplay!' is not a role name: lower-case letters, digits, - and _, starting with a letter (64 at most)`. A reserved
  name keeps the shared validator's refusal (`implementer role 'director' is reserved`). The shared validator's own
  wording is unchanged, because `add-role` and the artifact readers use it too.

## Not changed

- **`switchyard new --from <artifact>`** provisions the roles the artifact records. An artifact is a full, explicit
  record of a choice, and root provisions from that file, so adding ops would mean rewriting it. `switchyard new` has
  no `--roles` flag; the programmatic `role_clis` input is unchanged as well.
- **`ops` typed on the numbered line** is answered "no choice matches", like any name that is not listed. Accepting it
  there would need a new attribute on the shared `Field` schema, which other boundary guards serialize field by field.
  The question says ops is always included, and ops typed as a name of one's own is accepted.
- **Existing tenants** are untouched: nothing here runs outside `switchyard new`.
- **List positions.** Ops was second, so a number typed from memory now picks the next role down (`2` is app).

## Docs

- `switchyard new --help` says every project has a Director and an ops implementer, and that you choose the other roles.
- The guide's `switchyard new` transcript (`docs/team-launcher.md`) shows the new question.
- The role-selection section of `docs/switchyard-project-setup-design.md` says ops is always present.

## Evidence

- **`tests/new_project_role_list_test.py`** runs on main first, from a git archive of the parent, then on this tree.
  - **On main:** the User's line and its spaced form are refused by the pattern until the question gives up, two names
    of one's own are refused too, ops is offered and in the default, and each added name uses an attempt.
  - **On this tree:**
    - both forms give exactly gameplay, graphics, generalist and ops, once each;
    - an invalid name is refused by name, in words, and its neighbours are kept;
    - the prompt, the confirmation and the refusal are pinned word for word;
    - a listed choice the validator would refuse is selected rather than validated;
    - six entries and then Enter work, and an entry that adds nothing still ends the question;
    - the defaults, custom roles only, and ops typed once or twice each give exactly one ops, asked its runtime, model
      and effort;
    - ops is not in the picker, and the later questions offer it as an owner;
    - `select_one`'s transcript, and the cap on five unmatched answers, are main's.
- **`tests/router_onboarding_test.py`** provisions its Router project from the implementers the guided defaults give
  (main, ops). On a real board built from that plan, Router's `router-assign --assignee ops` succeeds.
- **Guards re-pinned on purpose:**
  - `role_plan_prompt_boundary_test`: its recorded answers were regenerated by its own `run`, on a tree where the file's
    record reproduced byte for byte. Every plan is the old one with one ops added, after the other implementers. Three
    scripted answers that named list positions were renumbered.
  - `switchyard_parsers_boundary_test`: new's description.
  - `new_project_final_confirmation_test`: its one-implementer case names ops alone.
