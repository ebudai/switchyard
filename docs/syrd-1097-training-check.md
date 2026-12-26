# No training on a commercial project's data

SYRD-1097. The second rule that follows from [the commercial setting](syrd-1092-commercial-setting.md):

> A commercial project uses no provider, plan or model that uses the project's data for training.

## For the User

No provider lets a program read its training switch, so for a personal plan only you can say. You are asked once per
account, with the page to look at:

- by `switchyard new`, once its accounts are signed in, and by `set-commercial <project> yes`;
- at any time, for every account a project uses:

```bash
pkexec switchyard set-commercial porter --confirm-accounts
```

Only `y` counts. Enter, `n` or no answer leaves the account unconfirmed, and takes back an earlier yes on every
project. A yes holds for every project on this host that uses the same account. Signing in to another account asks
again.

`switchyard status` shows what is known of each account, for every project. It never shows which account it is. Run by
somebody who may not read the project's sign-in files, it says that the account could not be looked at from there, and
not that a rule is broken; `sudo switchyard status <project>` can look.

A Hermes pane that is running when you set a project to `yes` goes on without the exclusion of providers that collect
data until it is replaced. The command names each such role and its `restart-role` command. It asks the board what each
role runs now, so it also names one configured on another CLI that runs on a Hermes fallback; `restart-role` restarts that
one on its fallback. One that runs Hermes because of a complexity level's model, with no fallback recorded, is refused by
`restart-role`, and `switchyard restart <project>` replaces its pane.

For a project in a VM, answer there: `switchyard vm sapi -- sudo pkexec switchyard set-commercial sapi --confirm-accounts`.

## What happens

| What is known | Commercial project (`yes` recorded) | Not commercial |
| --- | --- | --- |
| The terms rule training out (an API key, a company's plan) | allowed | allowed |
| You confirmed it is off for this account | allowed | allowed |
| Nobody has confirmed it | refused, with the page and the command | allowed, never asked |
| It cannot be told which account it is | refused, saying how to make it known | allowed |
| Known to train | refused, saying where to turn it off | allowed |
| A free offer (`...:free`, `openrouter/free`) | refused, naming the paid model | allowed |

It is checked at a role's start, `set-role-runtime`, `add-role`, `rebind-director`, and before a fallback, listed or
ranked: the listener passes over a refused one and takes the next.

**Nothing running stops at the upgrade.**

- A project that records no setting: free offers are refused as a new choice. Its accounts are only listed in
  `switchyard status`.
- A project set to `yes` before this release: its roles go on starting on the accounts they have. `switchyard upgrade`
  and `switchyard status` say what is unconfirmed. Moving a role to another provider, a fallback included, needs that
  account confirmed. Once you run `set-commercial` again, with or without `--confirm-accounts`, a start needs it too,
  whatever you answered. An `n` for one project names the others still in this state.

`switchyard new` with `--yes` or no terminal asks nothing. On a commercial project it then says which roles will not
start, and the command above.

## What each provider says

Read on 2026-12-24, on the pages named. "Not stated" means those pages do not say. Installed then: Claude Code 2.1.354,
Codex 0.180.0, agy 1.6.1, Copilot CLI 1.0.102, Hermes 0.15.2.

| Account | Trained on? | Switch | Source |
| --- | --- | --- | --- |
| Claude Code, Free, Pro, Max | when the setting is on; its default is not stated | claude.ai/settings/data-privacy-controls | code.claude.com/docs/en/data-usage |
| Claude Code, Team, Enterprise | no, by the terms, unless an administrator joins the Development Partner Program | none needed | the same page |
| Claude API (`claude-sdk`) | no: "Anthropic may not train models on Customer Content" | none needed | anthropic.com/legal/commercial-terms |
| Codex, Free, Plus, Pro | on by default; Go is not named | chatgpt.com/#settings/DataControls, "Improve the model for everyone" | help.openai.com articles 7730893, 5722486, 11369540 |
| Codex, Business, Enterprise, Edu | not by default | none needed | help.openai.com article 5722486 |
| Codex on an API key | no, unless the organization opts in to sharing | none needed | developers.openai.com/api/docs/guides/your-data |
| agy, personal, paid plans included | used to "evaluate, develop, and improve"; the switch's default is not stated | agy's `/config`, "Enable Telemetry" | antigravity.google/terms, /docs/settings |
| agy, Gemini Team and Workspace plans | no | always off | antigravity.google/docs/plans |
| Copilot Free, Pro, Pro+, Max | on by default since 2026-04-24 | github.com/settings/copilot/features, "Allow GitHub to use my data for AI model training" | docs.github.com, "Managing Copilot policies"; the GitHub blog, 2026-03-25 |
| Copilot Business, Enterprise | no | none needed | the same page |
| OpenRouter itself | "OpenRouter Use of Inputs/Outputs" is off by default; on, it gives a 1% discount | openrouter.ai/workspaces/default/settings | openrouter.ai/docs/guides/privacy/data-collection |
| OpenRouter's providers | depends on the provider; free models have a data setting of their own | see below | openrouter.ai/docs/guides/privacy/provider-logging |
| Nous Portal | may be used for research; Privacy Mode opts out; its default is not stated | portal.nousresearch.com, Account Settings | portal.nousresearch.com/terms, /privacy |
| z.ai, consumer services | yes, with an opt-out | the page is not stated | docs.z.ai/legal-agreement/privacy-policy |
| z.ai, API | no, except to prevent abuse | none needed | docs.z.ai/legal-agreement/terms-of-use |
| z.ai GLM Coding Plan | not stated which of the two it is | not stated | docs.z.ai/devpack/overview, /faq |

Meta sells a cheaper tier in exchange for training. Switchyard has no Meta runtime, and in OpenRouter's model list of
2026-12-24 no Meta model has an id of its own for such a tier, so there is nothing to refuse by name. Hermes set to a
provider of its own is asked about like any other account.

- **Can a program read the switch?** For none of them: no page documents it, and no installed CLI prints it. Claude
  Code keeps only when its question was answered. agy keeps the choice with the account, not in its settings file.
- **Feedback is separate.** Sending `/feedback` or a thumbs up or down can hand over that conversation whatever the
  switch says (Claude, both kinds of account).
- agy's and Copilot's company plans cannot be told from a personal one here, so they are asked about too.

## OpenRouter

OpenRouter still offers `provider.data_collection: "deny"` in a request: "use only providers which do not collect user
data" (openrouter.ai/docs/guides/routing/provider-selection). Its page does not say how that combines with the
account's own setting; the request asks for the exclusion either way.

Hermes has a setting for it, `provider_routing.data_collection`, but sends it only with its main conversation. In
0.15.2 its subagents, helper tasks (compression, titles), mixture of agents and the summary at the iteration limit go
out without it. So on a project recorded as commercial, a role's pane runs Hermes through
`scripts/hermes_data_policy.py`. That adds the option inside Hermes's own process, to every request for a model that
goes to openrouter.ai.

What it cannot cover it refuses: Hermes's `--tui`, whose requests come from another process; a `hermes` whose Python
cannot be found; and a request whose body cannot be read. If no provider is left for a model, OpenRouter answers with
an error, and the role shows it.

A project that is not commercial, or records no setting, runs Hermes as before.

## How an account is told apart

| Runtime | Read from |
| --- | --- |
| `claude` | the account and organization ids and the plan in its `.claude.json` |
| `codex` | its own answer to `account/read` over `codex app-server` (about a second, no model call), from the owner's `~/bin` or `~/.local/bin` first, as a role's start finds it |
| `agy` | the sign-in line of its newest log |
| `copilot` | the last signed-in login in its `config.json` |
| `hermes` | the API key of each provider its configuration names, helpers and fallbacks included |

All of it belongs to the project's account, which can put any file there. So only that account reads or runs it. When
root asks (`switchyard status`, `set-commercial`, `new`), it starts one process as that account, through
`/usr/bin/sudo` and with an environment of its own, hands it the role's settings as data, and checks the answer's form.
Root itself opens none of these files and searches none of these directories.

Only a hash of it is kept, in root's project record beside the setting, with who answered and when:

```json
"accounts": [{"service": "GitHub Copilot", "account": "<32 hex digits>", "by": "eric", "at": "2026-12-24T15:00:00Z"}]
```

No name, address, key or hash is printed, logged or sent to the board. The rollout journal has the answers by service.

## Limits

- The files above belong to the project's account. This holds against mistakes, not against a role that rewrites them.
- An answer is as good as the day it was given: nothing notices a switch turned back on later.
- A program a role runs itself (`curl`, a second Hermes) is not covered.
- Hermes on a provider with no API key of its own (Nous Portal by login) cannot be told apart, so a commercial project
  is refused it.

## Code

`scripts/ticket_board/training_policy.py` has the accounts and the rule, `model_policy.RULES` applies it wherever a
model is chosen, `scripts/training_accounts.py` asks and keeps the answers. Tests: `tests/training_check_test.py`; the
listener's fallbacks are in `tests/commercial_project_test.py`.
