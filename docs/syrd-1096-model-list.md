# Choosing a role's model from one numbered list

SYRD-1096. Wherever Switchyard asks for a role's model, it shows a numbered list of models grouped by maker, then
entering a name, keeping the current one and going back. There are no prices. Since round 2 there is one question per
role: the list holds the models of every CLI, and the row chosen decides the runtime.

## Where it is asked

- `switchyard new`, for every role, Router, Detective, Librarian, Researcher and Planner included, and once for each
  kind of ephemeral worker. The list holds every CLI's models.
- `switchyard set-role-runtime` at a terminal with neither `--cli` nor `--model`: every CLI's models. With `--cli`
  and no `--model`: that CLI's models.
- `switchyard add-role` at a terminal with neither `--cli` nor `--model`, for a role not yet configured: every CLI's
  models, and Enter names none, on codex.
- After `switchyard new`, when a role's chosen model is not one its account offers: that CLI's models.

A command that says what it changes asks nothing: `--model` with `--cli`, `--effort`, `--compact-at` or
`--local-qwen`, a `--from` artifact, and any run without a terminal. `--model` without `--cli` still asks the runtime,
since the name alone is given. `--effort` or `--compact-at` without `--cli` keeps the role's runtime and model, with or
without a terminal. A `set-role-runtime` taking up a switch that was cut off asks nothing.

Naming no model (`k`) where the account refuses the configured one drops it, since it is not offered to keep.

## The screen

```text
  (lists read in this account, with no model call: Claude Code, Claude Agent
  SDK, Codex, Antigravity, GitHub Copilot)
  (Hermes: listed by OpenRouter's public model list)
director model:
 Anthropic
  1) Claude Opus 5.6  [recommended, default]
  2) Claude Opus 5.6, on the monthly API credits
  3) Claude Opus 5.5
  4) Claude Opus 5.5, on the monthly API credits
  5) Claude Opus 5.5, through GitHub Copilot
  (1-5 of 24: 'more' for the next page)
  25) Enter a model name  ('c')
  26) Name no model: Claude Code's own default  ('k')
  (number, part of a name to filter, Enter for the default, 'cancel' to stop)
director model [Claude Opus 5.6]:
```

A model several CLIs offer has one row for each way, next to each other, the way through the maker's own CLI first.
No row says how a CLI takes its effort. Effort is asked after the model, only where the chosen way has levels; an agy
model carries its level in its id, so none is asked. Hermes also has a row for the model its own setup names.

A typed name that one CLI's list has is taken on that CLI. A name that several have, or none, asks which way should
run it, and only then; Enter takes the maker's own CLI, else the role's default. A refused name is said why, a
retired one with its replacement, and asked for again; Enter there goes back to the list.

Enter takes what the prompt names: the model Switchyard recommends for that role where the list has it (Router Haiku,
a Researcher on agy Gemini Neon Low, else the runtime's default for a new role). With none recommended it keeps the
current model; a new role takes the first listed, or on Hermes names none, so Hermes uses its own configured model. On
OpenRouter that model is then [looked at](openrouter-free-models.md#a-role-with-no-model-of-its-own): a free one becomes the
role's own, any other needs a yes.

So on a role that stays on its runtime, Enter moves it to the recommended model when that is not the one it has; `k`
keeps it.

A long list is shown a screen at a time (`more`, `prev`); part of a name filters it, and a row's whole name takes
that row. A screen fits 80 by 24. Going back asks the question before: the previous role's model in `switchyard new`,
an optional role's own question for its model. From `set-role-runtime` and `add-role` it changes nothing.

## Where each list comes from

| Runtime | Read, in the role's account | Otherwise |
|---|---|---|
| `claude`, `claude-sdk` | Claude Code's cached model catalog, without disabled and deprecated models | release catalog |
| `codex` | Codex's `models_cache.json`, in its order, without the models it hides | release catalog |
| `agy` | `agy models` | release catalog |
| `copilot` | `copilot help config`: what the installed version knows | release catalog |
| `hermes` | OpenRouter's public list: every model that takes tool calls, free variants included | Hermes's cached list |
| `claude-glm` | nothing | release catalog |

The lines above the list say which were used, and say when a list could not be read, once a run; a CLI whose list
cannot be read, one not installed among them, gives the release catalog's models. No read is a model call. While
the account does not exist yet (`switchyard new`), only the release catalog is used, one line says so and every list
is marked `(recorded)`; the exception is Hermes, whose list
needs no account: it is a public page, fetched with no key. When Hermes is configured for a provider other than
OpenRouter, its own cached list for that provider is shown. Since every role's list now holds Hermes's models, that
page is fetched by every such question, once a run, with an 8 second limit; suites that ask one import
`tests/offline_model_list.py`, so they fetch nothing.

A name typed at `set-role-runtime`'s question is checked against the account exactly as `--model` is, which only
`agy models` can do: a name it does not list is refused before anything stops, what it offers is said, and the name is
asked for again. A list that cannot be read refuses nothing. At `switchyard new`, and at the question asked after the
account exists, a typed name is taken as written, as before.

## What is left out

- Retired models.
- On a commercial project, models it may not use ([the commercial setting](syrd-1092-commercial-setting.md)), free
  ones included ([the training check](syrd-1097-training-check.md)), with one line saying how many and why.

## Code

`scripts/model_menu.py` reads and shows a list. `scripts/model_rows.py` joins every CLI's list into one, names the
ways, asks the way of a typed name and returns the runtime and model. `model_validation._model_field` builds the one-CLI
question (`--cli`). `tests/model_menu_test.py` pins both, through the functions and through the real `input` on a
pseudo-terminal.
