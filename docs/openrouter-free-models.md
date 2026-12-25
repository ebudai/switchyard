# Free OpenRouter models through Hermes

A role can run Hermes on one of OpenRouter's free models, the ones whose id ends in `:free` (`z-ai/glm-5.3:free`). Its
requests go to that model only, never to one that costs money; [Not covered](#not-covered) names the exceptions. When the
account's free requests for the day are used up, the role is held until OpenRouter gives new ones, and its fallbacks take
over as for any other hold (SYRD-1091).

This applies by itself to every Hermes role whose model ends in `:free`, unless the account's `~/.hermes/config.yaml`
sends Hermes to a provider other than OpenRouter. Hermes roles on a paid or local model start and run as before.

## What OpenRouter allows

OpenRouter counts for the account, not for the key. Read on 2026-12-24 at <https://openrouter.ai/docs/api/reference/limits>:

| | Limit |
| --- | --- |
| Free requests per UTC day | 1,000 once the account has bought 10 credits, 50 before |
| Free requests per minute | 20 |
| Negative balance | Every request is refused, also to a free model |

One turn of a role is several requests, and every role on the same OpenRouter account spends from the same number.

Buying the 10 credits does not make a role here spend them: the role reaches free models only.

## Turn it on

1. The account that runs the project needs Hermes, and an OpenRouter key in `~/.hermes/.env` as `OPENROUTER_API_KEY`.
   `hermes model` puts it there. As a second barrier, set a low credit limit on the key itself, on
   <https://openrouter.ai/settings/keys>.
2. The project has to be recorded as not commercial ([the commercial setting](syrd-1092-commercial-setting.md)). On any
   other a free model is refused, whoever made it, because its terms can allow training on what it is sent
   ([the training check](syrd-1097-training-check.md)). A role already on one keeps running where nothing is recorded.
3. Move the role:

```bash
switchyard set-role-runtime syrd ops --cli hermes --model z-ai/glm-5.3:free --effort high --dry-run
switchyard set-role-runtime syrd ops --cli hermes --model z-ai/glm-5.3:free --effort high
```

Prefer an ephemeral implementer with fallbacks, so it has somewhere to go when the day's requests are used up. To turn it
off, move the role to another runtime or model with the same command.

A role with an operating-system account of its own gets the key in a file only its proxy reads, `openrouter.env` in the
role's Hermes home (`switchyard seed-role-credentials`). If its home still holds a `.env` from before, the start says so
and stops: move that file away.

## See what is left today

- `switchyard status` has a section `FREE OPENROUTER ROLES`: requests left today and when that was read, and whether the
  role is held or waits for a busy provider.
- `ticket-board-read holds` shows the count in the hold's message.

OpenRouter gives this count without asking a model. It is read when the role starts, at most every five minutes while it
works, and at a refusal.

## What happens at a limit

| OpenRouter says | What Switchyard does |
| --- | --- |
| The day's free requests are used up (429, `free-models-per-day`) | The turn ends. Every role on that account and allowance is held until the reset OpenRouter gives; fallbacks take over |
| Too many requests this minute (429, `free-models-per-min`) | The request waits until the minute is over. Nothing is held |
| The model's provider is busy or fails (429, 500, 502, 503 and the like) | The request is sent again after 5 seconds, then less often, for up to 25 minutes. After that the turn ends; nothing is held |
| No credit, or the key's own credit limit is reached (402) | The turn ends and the role is held. There is no reset time, so it is tried again every 30 minutes. The Director is told that a person has to look at the account |
| The model is gone, or no provider fits the account's data policy (404) | The turn ends with OpenRouter's message. Nothing is held, because waiting does not help |
| The conversation is too long, or the request is bad (413, 400) | Hermes may shorten the conversation and ask again. If it does not, the turn ends. Nothing is held |

Busy refusals do not seem to count against the day: on 2026-12-24, after 88 of them, OpenRouter had counted one request.

A hold ends early when any role on that account gets an answer again, for example after the User has added credit.

When a refusal ends the turn, the pane shows "HTTP 422" and the reason, whatever number OpenRouter gave. The proxy
changes the number because Hermes does not send a request again after a 422. Only 413 and 400 reach Hermes unchanged.

## How paid models are kept out

Hermes alone does not do it. Its helper tasks (titles, compression, vision and others) pick a paid OpenRouter model when
they are left to choose, and `/model` or a fallback can name one. So:

- **The key** is read by a small proxy that starts with the pane and ends with it. Hermes gets only that proxy's address
  and a token, and the proxy answers only that Hermes process. A command the model runs finds neither the key nor a
  usable token.
- **The model:** the proxy forwards requests for the role's own model and refuses every other one. It also leaves out
  what OpenRouter charges for beside the model: its plugins, its own web search and a list of other models to try. A
  message with a file in it is refused, because OpenRouter reads PDFs with a paid service.
- **Hermes's configuration** is a private copy, written at every start: the main agent, subagents and every helper task
  use the role's model, and there is no fallback. The account's `provider_routing` still applies, such as
  `data_collection: deny`. The account's own Hermes setup is not changed.
- **Nothing falls back:** with no key, another key in the role's home, or a configuration that is not this one, the pane
  does not start and says why.
- **`switchyard validate-models`** asks its question through the same proxy.

One limit remains. The key file belongs to the account that runs the project, so a program written to read that account's
files could read it. The credit limit on the key covers that case.

## A role with no model of its own

A Hermes role that names no model runs the default of the account's Hermes setup (`~/.hermes/config.yaml`). On OpenRouter
that can cost money: the default may be a paid model, and beside a free one Hermes's helper tasks may pick a paid model by
themselves. So `set-role-runtime` and `switchyard new` look at that default (SYRD-1141):

| The account's Hermes default | What happens |
| --- | --- |
| Ends in `:free` | It becomes the role's own model, and the command says so. The role runs behind the proxy like any other here |
| Another OpenRouter model | The command says that the role can spend money on OpenRouter and asks; Enter means no |
| Cannot be read, names no model, or may be on OpenRouter as far as the setup tells | The same question |
| A local model, or another provider | Nothing: the role runs as before |

Without a terminal, and in `switchyard new --yes`, that question is not asked: the command refuses and names
`--allow-paid-openrouter`. Only the User agrees to the cost. The yes holds for that role and that default, and is kept only
if the command goes through; another default is asked about again. After a no, `switchyard new` has created everything but
starts no role, and prints the commands to go on with.

What counts as OpenRouter is where Hermes itself then goes (0.15.2), which is not always what the setup seems to say:

- **No `provider`:** OpenRouter, even beside a `base_url`, which Hermes ignores there. A local model needs
  `provider: custom` (or `auto`) with its `base_url`.
- **`custom`, `ollama` and the like without a `base_url`:** OpenRouter.
- **A provider the setup describes itself** (`custom_providers`, `providers`): OpenRouter when its address is.
- **`${NAME}` as provider or address, or a provider Switchyard does not know:** open, so the question is asked.

`scripts/hermes_provider.py` has this rule. It also decides whether a role on a `:free` model gets the proxy. On a
commercial project Hermes is refused without a named model, as before.

**A role that is already so** starts as it did. Its start says once that it can spend money, and the Director gets one
notice with the command that settles it. Both come again only if the account's default changes.

`scripts/hermes_default_model.py` has the rule, and `tests/hermes_default_model_test.py` its tests.

## Not covered

- **A Hermes role that already runs with no model of its own,** or one added by `add-role` without `--model`: it runs the
  account's Hermes default without the proxy, and can spend money. Its start says so once and the Director is told; it is
  not stopped. See [A role with no model of its own](#a-role-with-no-model-of-its-own).
- **Hermes on another provider whose fallbacks or helper tasks use OpenRouter,** or one sent there by `CUSTOM_BASE_URL` in
  Hermes's own `.env`: only the main model's provider in `config.yaml` is looked at.
- **A person typing `/model ... --provider ...` in the pane:** Hermes then talks to that provider directly, with whatever
  sign-in for it the account has. The agent itself cannot do this.
- **A free model as a fallback only:** the role runs behind the proxy while it is on the fallback, but `switchyard status`
  lists only roles whose own model is free.
- **OpenRouter through `claude-glm`:** [that runtime](glm-coding-plan.md) recognises z.ai's limits only. OpenRouter's
  daily limit ends the turn there and holds nothing.
- **Several OpenRouter accounts in one project:** the roles are held separately. When both run out on the same day, the
  Director gets one notice, for the first. `ticket-board-read holds` shows both.

Several projects on one account: [Shared allowances](shared-allowances.md) says how the day's requests and the requests a
minute are shared out between them.

For a test without the network, `SWITCHYARD_OPENROUTER_ENDPOINT` names a stand-in on `http://127.0.0.1`; no other address
is accepted.
