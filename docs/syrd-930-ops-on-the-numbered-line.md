# SYRD-930: `ops` on the role picker's numbered line is accepted, and `cancel` in the custom entry is pinned

Audit's note 1 and one surviving Audit mutant (CANCELOFF) on SYRD-929.

## `ops` on the numbered line

SYRD-929 took ops off "Other implementer roles", because every new project has it. Typing it there anyway, as someone
used to the old `[main, ops]` default will (`main ops`), got "no choice matches 'ops'" and used up an attempt, under a
description that says ops is always included.

- **The declaration.** A field's validator may carry `always_included`, the names its caller adds itself
  (`terminal_select.ALWAYS_INCLUDED`). The roles field's validator carries `("ops",)`. It sits on the validator rather
  than on `Field` because the schema is serialized field by field by the boundary guards, which therefore stay
  byte-identical, `role_plan_prompt_boundary_test`'s record included.
- **On the numbered line,** `select_many` takes a token that names no listed choice but is a declared name (in any case)
  as that name, once, without a refusal and without using an attempt. The role plan already keeps exactly one ops, after
  the others, so `main ops`, `main,ops` and `main OPS` give main + ops.
- **Ops alone** (`ops`, `OPS`) is the whole choice: ops only. That is a legal project, and Router is then not offered.
  The selector says so: `switchyard: ops only -- always included, and nothing else was chosen`.
- **Unchanged:**
  - `director` on the numbered line is answered as before ("no choice matches 'director'"); in the custom entry it is
    "reserved".
  - A field whose validator declares nothing refuses an unlisted name, as before.
  - The custom entry already accepted `ops` (SYRD-929).

## `cancel` in the custom entry

`_custom_values` treats a line that is just `cancel` as cancelling the question. This is now pinned: without the check,
`cancel` is a valid role name and would quietly become a role. (SYRD-931 since made the role plan report a cancel as
"switchyard: cancelled; nothing was created", and refuses `cancel` as a role name: `docs/syrd-931-role-plan-cancel.md`.)

## Evidence

`tests/new_project_role_ops_line_test.py` runs on main (59fc1bb2) first, from a git archive.
- **On main,** `main ops`, `main,ops` and `main OPS` are refused and asked again. Ops alone falls back to the default.
  Four refusals and then `main ops` end the question.
- **On this tree:**
  - the three forms give main + ops at once, silently;
  - ops alone, in either case, gives ops only, with the confirmation, and Router is not offered;
  - four refusals and then `main ops` still give main + ops;
  - `director` and a field that declares nothing are answered exactly as on main;
  - a declared name typed twice is kept once;
  - `c` then `cancel` cancels at once, with no role named cancel.
