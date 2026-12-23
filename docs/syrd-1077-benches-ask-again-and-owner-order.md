# SYRD-1077: ask again about refused benches, and keep the owner order

Follow-up to SYRD-1040.

## Ask again

Ephemeral benches cannot compose with a plan gate owned by an implementer the
bench deactivates, or with research owned by the only implementer. `switchyard
new` asked the benches question last and ended on such a choice, losing every
answer.

The wizard now prints the refusal and asks `Which answer to change`:

- **the benches** (the default): the benches question again. Every benches size
  has the same conflict, so only `off` passes, and the plan or research answer
  stays as chosen.
- **the plan gate** or **the research stage**, whichever is in the way: that
  question again, then the benches question.

It repeats until the answers compose. `benches_onboarding.prompt_selection`
takes `ask_research` and `ask_plan`, the same questions the role plan asked the
first time, and returns the research, plan gate and benches selections that the
plan is built from. `owner_conflict` names which answer is in the way and why, in
the words SYRD-1040 refused with; it replaces `require_compatible_owners`, whose
only caller was the benches question.

`--ephemeral` and `--from` are not asked about: they refuse and stop at the
preflight, before anything is created, as before.

## Owner order

`enable` takes the replaced roles out of each stage's owners, and `disable`
appended them back. An owner that stayed, the Planner in Implementation, came
out first. The first Implementation owner is the default template for roles
enabled later, so a Librarian would have started from the Planner's settings.

`enable` now records the owner list of every stage a deactivated role owns
(`ephemeral.restore.owners` in the launcher config). `disable` puts the owners
present back in that order; an owner added while the benches were on follows
them, and one removed meanwhile stays removed.

A record written before this change has no `owners` key, and `disable` restores
it as it did.
