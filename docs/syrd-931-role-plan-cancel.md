# SYRD-931: a cancel in `switchyard new`'s role plan says so; `cancel` is never a role name

Audit's notes 2 and 3 and its surviving MSGANY mutant on SYRD-930.

## A cancel is told apart from running out of attempts

`terminal_select.Cancelled` was raised two ways that looked the same: `cancel` typed at a question, and a question that
ran out of attempts. Every role-plan question mapped it to "switchyard: too many invalid answers for …", so a deliberate
cancel was reported as five wrong answers. The per-role runtime, model and effort questions didn't map it at all, so a
cancel there escaped `switchyard new` as a `Cancelled` traceback. Running out of attempts there escaped the same way.

- **`Cancelled.deliberate`** is True for a typed `cancel` (in `select_one`, `select_many` and both custom entries,
  `ask_bool` and `ask_text`) and False when the attempts run out. `str()` is still the field's name, so callers and
  guards that read it are unchanged.
- **`Cancelled.refusal(what)`** is the message to stop with: "switchyard: cancelled; nothing was created" for a cancel, and
  "switchyard: too many invalid answers for <what>" otherwise. Every place the role plan stops on a `Cancelled` uses it,
  so no module repeats the wording:
  - the implementer roles;
  - Router and Router's runtime, model and effort;
  - the documentation gate;
  - the research stage and its Researcher;
  - the plan gate;
  - the ephemeral benches.
- **The role plan** now catches a `Cancelled` from each role's runtime, model and effort questions too. A cancel there says
  "cancelled; nothing was created". Running out of attempts names the question, for example "too many invalid answers
  for director runtime".
- "Nothing was created" is true at every one of these questions: the role plan runs before the review, the confirmation
  and P1.
- **Not changed:** the yes/no questions ("Include designer role") answer `cancel` with "answer yes or no", as before.
  `_prompt_cli` keeps its message: it is not part of the role plan.

## `cancel` is never a role name

The roles field's validator refuses `cancel`, in any case, with
`'cancel' is not a role name: it is the word that cancels a question`.
- In the custom entry, a line that is just `cancel` still cancels the question.
- A `cancel` among other names is refused by name, and the other names are kept. This is the chosen behaviour: a line
  of names is never thrown away for one word, the same rule as any other refused name.
- On the numbered line, `main cancel` is "no choice matches 'cancel'", as before.

## The ops-only line

"ops only -- always included, and nothing else was chosen" is said only when the declared names are the whole answer.
It is now pinned that `main ops` prints no line containing "only -- always included".

## Evidence

- **`tests/new_project_role_cancel_test.py`** runs on main (1c0df740) first, from a git archive, with each question
  answered by its prompt.
  - **On main:** a cancel at the implementer roles, Router and the four optional stages reads "too many invalid
    answers". At a runtime or model question, a cancel or running out of attempts escapes as `Cancelled`.
    `gameplay cancel` makes a role named cancel.
  - **On this tree:** a cancel at each of eleven role-plan questions ends with "cancelled; nothing was created", and
    nothing is asked after it. Running out of attempts keeps its message, at the implementer roles, at Router and, now
    named, at a runtime question. `cancel` among names is refused by name and the rest kept. `main ops` prints no
    ops-only line, while ops alone does.
- **`role_plan_prompt_boundary_test`:**
  - The role plan reads `terminal_select` once more, for the runtime questions' cancel.
  - The four recorded cancels' answers were re-recorded. Their transcripts and calls are unchanged. The record
    reproduced byte for byte on main first.
- **`new_project_role_ops_line_test`:** SYRD-930's cancel case now expects the cancel message.
