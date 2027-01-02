# Choosing a role's model from one numbered list

SYRD-1096. Wherever Switchyard asks for a role's model, it shows a numbered list of models grouped by maker, then
entering a name, keeping the current one and going back. There are no prices. Since round 2 there is one question per
role: the list holds each distinct model once (native-CLI models plus Hermes's own default and the release's Hermes models (now Qwen4 Max, `qwen/qwen4-max`)), and the row chosen
decides the runtime.

## Where it is asked

- `switchyard new`, for every role, Router, Detective, Librarian, Researcher and Planner included, and once for each
  kind of ephemeral worker. The list holds the curated distinct models (native CLIs, plus Hermes's own default and the release's Hermes models (now Qwen4 Max, `qwen/qwen4-max`)).
- `switchyard set-role-runtime` at a terminal with neither `--cli` nor `--model`: the same distinct-model list. With
  `--cli` and no `--model`: that CLI's models.
- `switchyard add-role` at a terminal with neither `--cli` nor `--model`, for a role not yet configured: the same
  distinct-model list, and Enter names none, on codex.
- After `switchyard new`, when a role's chosen model is not one its account offers: that CLI's models.

A command that says what it changes asks nothing: `--model` with `--cli`, `--effort`, `--compact-at` or
`--local-qwen`, a `--from` artifact, and any run without a terminal. `--model` without `--cli` still asks the runtime,
since the name alone is given. `--effort` or `--compact-at` without `--cli` keeps the role's runtime and model, with or
without a terminal. A `set-role-runtime` taking up a switch that was cut off asks nothing.

Naming no model (`k`) where the account refuses the configured one drops it, since it is not offered to keep.

## The screen

On a terminal 40 lines high (at 80 by 24 the first page ends after Gemini Neon, with `(1-9 of 15: 'more' for the next page)`):

```text
  (lists read in this account, with no model call: Claude Code, Claude Agent
  SDK, Codex, Antigravity, GitHub Copilot)
  (Hermes: the release's Hermes models)
director model:
 Anthropic
  1) Claude Opus 5.6  [recommended, default]
  2) Claude Fable 5.2
  3) Claude Sonnet 5.6
  4) Claude Haiku 5.5
 OpenAI
  5) GPT-6.1-Sol
  6) GPT-6.3-Astra
  7) GPT-6.1 Terra
  8) GPT-6-Luna
 Google
  9) Gemini Neon
  10) Gemini Carbon
  11) Gemini Helium
  12) Orchestrator (Neon)
  13) Orchestrator (Carbon)
 Hermes
  14) Hermes's own default model, as its setup names it
 Alibaba
  15) Qwen4 Max
  16) Enter a model name  ('c')
  17) Name no model: Claude Code's own default  ('k')
  (number, part of a name to filter, Enter for the default, 'cancel' to stop)
director model [Claude Opus 5.6]:
```

Each distinct model appears once, with no duplicate rows for different harnesses or billing modes. The model chosen
decides the runtime: Claude models run through Claude Code (`claude`), OpenAI/GPT models through Codex (`codex`),
Gemini models through Antigravity (`agy`), and other models through Hermes (`hermes`) — or, if several non-native
harnesses offer the same model, Switchyard asks which harness should run it. Native-CLI models (Anthropic, OpenAI,
Google) appear first so all three makers are visible right away, followed by Hermes's own default and the release's Hermes models (now Qwen4 Max, `qwen/qwen4-max`). To put a role on a harness the list does not show - the monthly API credits (`claude-sdk`), GLM through Claude Code (`claude-glm`) or GitHub Copilot (`copilot`) - pass `--cli` to `switchyard set-role-runtime` or `switchyard add-role`. `switchyard new` does not offer them.

Effort is asked after the model wherever the chosen model has levels. For Antigravity (`agy`) models whose effort level
is encoded in the model id (such as `gemini-4-neon-{low,medium,high,xhigh}`), the model list shows one row per model
family (`Gemini Neon`) and delay-selects the effort level at the effort stage, resolving to the concrete `agy` model
id. Typing a concrete leveled id directly skips the effort question.

A typed name that its maker's native CLI lists is taken on that CLI; otherwise a name that one CLI's list has is taken
on that CLI. A name that several non-native CLIs have, or none, asks which way should run it, and only then; Enter
takes the maker's own CLI, else Hermes or the role's default. A refused name is said why, a retired one with its
replacement, and asked for again; Enter there goes back to the list.

Enter takes what the prompt names: the model Switchyard recommends for that role where the list has it (Router Haiku,
a Researcher on agy Gemini Neon Low, else the runtime's default for a new role). With none recommended it keeps the
current model; a new Codex role takes `GPT-6.1-Sol` wherever the account lists it (falling back to the first listed
otherwise), other new roles take the first listed, and on Hermes a new role names none, so Hermes uses its own
configured model. On OpenRouter that model is then
[looked at](openrouter-free-models.md#a-role-with-no-model-of-its-own): a free one becomes the role's own, any other
needs a yes.

So on a role whose runtime has a recommended model (`claude`, `agy`), Enter moves it to that model when it is not the
one it has; `k` keeps it. On `claude-sdk` (no row of its own in the unified list) and on Codex (no recommended model),
Enter keeps the role's current program and model.

A long list is shown a screen at a time (`more`, `prev`), sized to the terminal's height (at least 80 by 24); part of a
name filters it, and a row's whole name takes that row. Going back asks the question before: the previous role's model
in `switchyard new`, an optional role's own question for its model. From `set-role-runtime` and `add-role` it changes
nothing.

## Where each list comes from

| Runtime | Read, in the role's account | Otherwise |
|---|---|---|
| `claude`, `claude-sdk` | Claude Code's cached model catalog, without disabled and deprecated models | release catalog |
| `codex` | Codex's `models_cache.json`, in its order, without the models it hides | release catalog |
| `agy` | `agy models` | release catalog |
| `copilot` | `copilot help config`: what the installed version knows | release catalog |
| `hermes` | Hermes's own default and the release's Hermes models (now Qwen4 Max, `qwen/qwen4-max`) in the unified menu; `--cli hermes` reads OpenRouter's public list (every model that takes tool calls, free variants included) | Hermes's cached list |
| `claude-glm` | nothing | release catalog |

The lines above the list say which were used, and say when a list could not be read, once a run; a CLI whose list
cannot be read, one not installed among them, gives the release catalog's models. No read is a model call. While
the account does not exist yet (`switchyard new`), only the release catalog is used, one line says so and every list
is marked `(recorded)`. In the unified menu Hermes shows only its own default and the release's Hermes models (Qwen4 Max) (rather than all of OpenRouter);
when `--cli hermes` is passed explicitly, OpenRouter's public list is fetched (once a run, with an 8 second limit), or
Hermes's own cached list when Hermes is configured for another provider. Suites that ask one import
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

`scripts/model_menu.py` reads and shows a list. `scripts/model_rows.py` joins every CLI's list into one row per
distinct model and picks the runtime from the maker. It asks the way of a typed name, or of a model that several
non-native CLIs offer, and asks the level of an agy family, then returns the runtime and model. `model_validation._model_field` builds the one-CLI
question (`--cli`). `tests/model_menu_test.py` pins both, through the functions and through the real `input` on a
pseudo-terminal.
