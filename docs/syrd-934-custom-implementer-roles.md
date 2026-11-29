# SYRD-934: a project's own implementer roles are composed into its workflow; a plan that cannot be is refused before "Proceed?"

## What the User hit

rlg was the first tenant made with SYRD-929's role list. Its roles were designer, director, audit, gameplay, graphics,
generalist, ops, router and librarian. After "Proceed? y", phase 2 made `rlg-agent`, the repository and the onboarding
docs. Phase 3 then refused:

```
switchyard: rlg needs a declared workflow, and this project's could not be composed: roles ['gameplay', 'generalist',
'graphics'] act in this tenant's workflow but have no description in the shipped workflow, so their kind and
capabilities would have to be invented
```

The picker has offered roles of one's own since SYRD-115, but nothing had ever provisioned one end to end. There were
two faults: such a role could not be composed, and the refusal came after the account existed.

## 1. A project's own implementer is a named copy of a shipped one

Since SYRD-860, `legacy_workflow.compose_legacy_workflow` builds every new tenant's declared workflow. It takes each
role's description (kind, label, capabilities) from the shipped document by name, and refuses a role that document has
never described.

Now a role the stages and transitions name, that is one of the plan's `implementer_roles` and that the shipped document
does not describe, is described as a copy of the first shipped implementer the project runs. That is `ops` in every
project `switchyard new` makes (SYRD-929). The copy:
- has the same kind and capabilities as the source;
- has its own name and label (`gameplay`, `Gameplay`) and no `presentation_label` of the source's;
- has `template_role` naming the source, so the declaration says what it was copied from;
- has its runtime, target and slot from its own pane, as every role's are;
- is listed right after the source, in the order the roles were chosen.

**Its authority isn't copied, because it is already the seed's.** `project_workflow_stages` and
`project_workflow_transitions` give every implementer the same Implementation ownership and transition rights. So a
custom role is an Implementation owner, and Router assigns to it as it does to ops.

**`template_role` is the source the project runs, not always `main`.** The validator requires a declared template, and
rlg has no main. The custom role has its own launcher entry from provisioning, so `template_role` doesn't change its
model or effort (`workflow_launcher.project_roles` copies a template only for a role with no entry).

**Nothing is invented:**
- If the project runs no shipped implementer to copy (only roles of its own, possible only through a hand-written
  artifact), it is refused, naming the roles.
- A role that isn't one of the plan's implementers is still refused as undescribed.
- Nothing is widened to other kinds.

`adopt-workflow` uses the same composer, so an older tenant with an implementer of its own would also adopt now; none
is known.

## 2. Composed before "Proceed?"

The chain `new_project_command` ran on its plan is now `new_project_workflow.compose`, and `new_project_command` calls
it. The chain is:
- the workflow the plan describes, or the one it was given;
- then Router, the documentation gate, the research stage, the plan gate and the ephemeral benches.

`switchyard new` runs the same chain (`new_project_workflow.preflight`) on its choices right before the confirmation.
- It builds the plan as phase 3 will. `build_plan` only computes names and paths.
- It starts from the workflow phase 3 will start from: `--workflow-config`, else the plan's own. (A design artifact
  that carries a workflow of its own is refused as it is loaded, before this.)
- It prints nothing.

A refusal is the one phase 3 would give, so it says what is wrong, and it comes before the confirmation is asked, with
nothing created. To see the workflow it may compose onto, the choices phase now takes `workflow_config`.

## 3. rlg's state resumes

rlg has its account, repository and docs and no board. A rerun of `switchyard new` with the same roles goes through the
phases again, which already tolerate an existing owner account, repository and docs. Phase 3 now composes, so it
finishes. The VM proof reproduces rlg's state with the release rlg was made with, then reruns on this one.

## Evidence

- **`tests/new_project_custom_roles_test.py`** runs on main (75472619) first, from a git archive.
  - **On main,** rlg's roles are refused at composition. An artifact naming only roles of its own is asked "Proceed?"
    and reaches phase 1.
  - **On this tree,** rlg's whole plan composes and validates: Router, the Librarian and the plan gate (owned by the
    designer). Each custom role:
    - is an active implementer with ops's capabilities and `template_role` ops;
    - has its own label, target, runtime and slot (3, 4, 5);
    - owns Implementation, and acts in exactly the transitions ops acts in.
  - **Router's template** is gameplay.
  - **Refusals:** roles of one's own with no shipped implementer are refused by name. The unusable artifact is refused
    before "Proceed?", with phase 1 never reached, nothing created and no command run.
  - **The interactive picker's own roles** go on to phase 1.
- **`router_onboarding_test`:** a Router project with rlg's implementers is provisioned, its workflow is applied to a
  fresh board, and Router's `router-assign --assignee gameplay` succeeds there.
- **VM proofs (tests/vm_kit, stand-in Codex):**
  - **fresh:** rlg's exact plan provisioned completely;
  - **resume:** rlg's state reproduced with main's release, then the same `switchyard new` rerun on this one.

  Each one proves:
  - the declared workflow lists each custom role as an implementer;
  - Router, the Librarian and the plan gate are there;
  - each custom role's pane registers, matching its declaration;
  - Router assigns a ticket to gameplay from its own pane.
- **Guards re-pinned on purpose:**
  - `new_project_phases_boundary_test`: the preflight's import, a recorded stand-in for it checked to run right before
    the confirmation, and the phase's new `workflow_config` input.
  - `new_project_command_boundary_test`: its imports, now that the plan gate's and benches' moved with the chain.
