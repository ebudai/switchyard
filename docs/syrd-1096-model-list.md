# Choosing a role's model from one numbered list

SYRD-1096. Wherever Switchyard asks for a role's model, it shows every model the role's CLI offers, numbered and
grouped by maker, then entering a name, keeping the current one and going back. There are no prices.

## Where it is asked

- `switchyard new`, for every role, after its runtime.
- `switchyard set-role-runtime` at a terminal without `--model`, on a new runtime or the same one.
- After `switchyard new`, when a role's chosen model is not one its account offers.

A command that says what it changes asks nothing: `--model`, `--effort`, `--compact-at` or `--local-qwen` on the
role's runtime, a `--from` artifact, and any run without a terminal. Neither does a `set-role-runtime` taking up a
switch that was cut off. `add-role` asks no model question (`--model` names one).

## The screen

```text
  (listed by Claude Code's model list in this account)
audit model:
 Anthropic
  1) Opus 5.6  [recommended, default]
  2) Fable 5.2
  3) Sonnet 5.6  [current]
  4) Haiku 5.5
  5) Enter a model name  ('c')
  6) Keep the current one (claude-sonnet-5-6)  ('k')
  7) Go back  ('b')
  (number, part of a name to filter, Enter for the default, 'cancel' to stop)
audit model [Opus 5.6]:
```

Enter takes what the prompt names: the model Switchyard recommends for that role where the list has it (Router Haiku,
a Researcher on agy Gemini Neon Low, else the runtime's default for a new role). With none recommended it keeps the
current model; a new role takes the first listed, or on Hermes names none, so Hermes uses its own configured model. On
OpenRouter that model is then [looked at](openrouter-free-models.md#a-role-with-no-model-of-its-own): a free one becomes the
role's own, any other needs a yes.

So on a role that stays on its runtime, Enter moves it to the recommended model when that is not the one it has; `k`
keeps it.

A long list is shown a screen at a time (`more`, `prev`); part of a name filters it. A screen fits 80 by 24.
Going back returns to the runtime question; where `--cli` named the runtime, it changes nothing.

## Where each list comes from

| Runtime | Read, in the role's account | Otherwise |
|---|---|---|
| `claude`, `claude-sdk` | Claude Code's cached model catalog, without disabled and deprecated models | release catalog |
| `codex` | Codex's `models_cache.json`, in its order, without the models it hides | release catalog |
| `agy` | `agy models` | release catalog |
| `copilot` | `copilot help config`: what the installed version knows | release catalog |
| `hermes` | OpenRouter's public list: every model that takes tool calls, free variants included | Hermes's cached list |
| `claude-glm` | nothing | release catalog |

The line above the list says which was used, and says when a list could not be read. No read is a model call. While
the account does not exist yet (`switchyard new`), only the release catalog is used, except for Hermes, whose list
needs no account: it is a public page, fetched with no key. When Hermes is configured for a provider other than
OpenRouter, its own cached list for that provider is shown.

A name typed at `set-role-runtime`'s question is checked against the account exactly as `--model` is, which only
`agy models` can do: a name it does not list is refused before anything stops, what it offers is said, and the name is
asked for again. A list that cannot be read refuses nothing. At `switchyard new`, and at the question asked after the
account exists, a typed name is taken as written, as before.

## What is left out

- Retired models.
- On a commercial project, models it may not use ([the commercial setting](syrd-1092-commercial-setting.md)), free
  ones included ([the training check](syrd-1097-training-check.md)), with one line saying how many and why.

## Code

`scripts/model_menu.py` reads and shows the list. `model_validation._model_field`, which every model question already
went through, builds the question from it and hands the asking to it (`terminal_select.ASKS_ITSELF`), so there is one
screen. `tests/model_menu_test.py` pins it, through the functions and through the real `input` on a pseudo-terminal.
