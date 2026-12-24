# SYRD-1088: ask again about benches without the audit role

Follow-up to SYRD-1077.

`switchyard new` asked whether to include `audit` first and about the benches
last. Choosing benches without audit ended the command after the wizard
(`require_audit`), losing every answer.

The benches question now treats it like its other conflicts: it prints the same
refusal and asks `Which answer to change`.

- **the benches** (the default): the benches question again; only `off` passes.
- **the audit role**: audit's runtime, model and effort questions, then the
  benches again. The role goes where answering yes would have put it, after the
  Director, so the finished plan is the same as if audit had been included at
  the start.

Audit is checked before the plan and research conflicts, so one plan can meet
both, each asked about in turn. A `cancel` at any of these questions says that
nothing was created.

`--ephemeral` and `--from` are not asked about. `require_audit` still refuses
them after the role plan, before anything is created.

The three benches cases SYRD-1077 left untested are now in
`tests/ephemeral_benches_test.py`: the cancel, the research and plan answers
under `--ephemeral`, and the owner order of a stage only an auditor owns.
