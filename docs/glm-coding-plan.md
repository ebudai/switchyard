# GLM through Claude Code: the `claude-glm` runtime

A role can run the ordinary interactive Claude Code on a GLM model instead of a Claude plan. The runtime is called
`claude-glm`. The role itself declares which seller's endpoint it uses and which model it asks for. The runtime is a runtime of its own, beside `claude`, so a role says plainly which plan it spends, a limit
on one plan never holds the other, and a GLM implementer counts as another model family than a Claude reviewer.

`switchyard new` does not offer it. A role is moved to it with `switchyard set-role-runtime`.

A commercial project uses no Chinese provider and no provider whose terms allow training (or are not known). z.ai is a
Chinese provider, so using `https://api.z.ai/api/anthropic` is only for a project that is not commercial — the User sets
that first, or every step below is refused ([the commercial setting](syrd-1092-commercial-setting.md)):

```bash
pkexec switchyard set-commercial syrd no --reason "the code is public"
```

On a commercial project, `claude-glm` is allowed with a known non-Chinese host that runs the model itself (not a
forwarding or decentralized proxy such as OpenRouter, Hugging Face, Venice, Together AI, DeepInfra, or Fireworks's
global endpoint) and whose terms rule out training — for example Ollama's cloud (`https://ollama.com`, key file
`~/.config/switchyard/glm-ollama.com.key`).

## The endpoint and the model

| | Where it is declared | For z.ai |
| --- | --- | --- |
| Endpoint | `endpoint` on the role, in the project's workflow document | `https://api.z.ai/api/anthropic` |
| Model | the role's model, `--model` of `set-role-runtime` | `glm-5.4` |
| Key | a file named for the endpoint's host, in `~/.config/switchyard` | `glm-api.z.ai.key` |

This guide is written for z.ai, the only seller this was built and tested with. Another seller's endpoint has to accept
Claude Code's own requests (Anthropic's Messages API) and a bearer token. Use the address and the model id from that
seller's Claude Code page. The model id must be a GLM one: `glm-...`, with or without a prefix such as `z-ai/`.

The endpoint must be a plain `https` address, without a user name, query or fragment, and never Anthropic's. The board
refuses a document that puts a role on `claude-glm` without one.

## What the User buys

At z.ai, the **GLM Coding Plan**, at <https://z.ai/subscribe>. Prices and allowances change, so check that page. On 2026-12-23
the allowances were:

| Plan | Credits per 5 hours | Credits per week |
| --- | --- | --- |
| Lite | 2,000 | 10,000 |
| Pro | 12,000 | 60,000 |
| Max | 28,000 | 140,000 |

For GLM-5.4, credits = (input tokens x 4.6 + cached input tokens x 1.1 + output tokens x 16) / 10,000. Outside
14:00-18:00 Singapore time on weekdays, a request costs half of that.

The plan renews by itself. To stop it, cancel at least 3 days before the renewal date: z.ai's pages give two different
notice periods, and this is the longer one.

## Put the key in place

Create an API key at <https://z.ai/manage-apikey/apikey-list>. It goes into one file that only the account running the
project can read. Do not send it through chat or put it on the board.

These commands work in fish, bash and zsh, from the User's own account. Replace `switchyard-agent` with the account
that runs the project. The last one waits for the key: paste it, press Enter, then Ctrl-D. The key is shown while you
paste it, and is not kept in the shell's history.

```fish
sudo -u switchyard-agent mkdir -p /home/switchyard-agent/.config/switchyard
sudo -u switchyard-agent chmod 700 /home/switchyard-agent/.config/switchyard
sudo -u switchyard-agent sh -c 'umask 077; cat > /home/switchyard-agent/.config/switchyard/glm-api.z.ai.key'
```

For another seller, the file is `glm-<host>.key`, with the host of its endpoint. A key is only ever sent to the host its
file is named for.

Then check it. Replace `syrd` with the project:

```fish
sudo -u switchyard-agent -i /usr/local/lib/switchyard/syrd/claude-glm --check-auth https://api.z.ai/api/anthropic
```

It prints `claude-glm: ready` or the one thing that is missing. It sends nothing, so it cannot tell whether the seller
accepts the key; the role's first turn does that.

The file must be a regular file of that account, mode 0600, holding the key on one line. Claude Code itself must be
installed, and that account must have finished its first run once and trust the role's worktree. A role that already ran
on `claude` there has both. Without the trust, the switch stops at Claude Code's question, says so and undoes itself.

## Turn it on

Use an ephemeral implementer with ranked fallbacks, so it has somewhere to go when the plan runs out. The Director
first declares the endpoint, with `CONFIG` set to the project's launcher config:

```bash
ticket-board-workflow show --board-url "$TICKET_BOARD_URL" > /tmp/workflow-show.json
python3 -c '
import json
w = json.load(open("/tmp/workflow-show.json"))
for role in w["document"]["roles"]:
    if role["name"] == "ops":
        role["endpoint"] = "https://api.z.ai/api/anthropic"
json.dump(w["document"], open("/tmp/workflow-doc.json", "w"), indent=2)
print("expected_revision:", w["revision"])
'
ticket-board-workflow apply --config "$CONFIG" --board-url "$TICKET_BOARD_URL" --socket "$TICKET_BOARD_SOCKET" --caller-role director --document /tmp/workflow-doc.json --expected-revision <rev> --dry-run
```

Run the last command again without `--dry-run`. This changes nothing yet for a role on another runtime. Then move the
role:

```bash
switchyard set-role-runtime syrd ops --cli claude-glm --model glm-5.4 --effort high --dry-run
switchyard set-role-runtime syrd ops --cli claude-glm --model glm-5.4 --effort high
```

Every ticket complexity level runs the role's own model and effort, so GLM-5.4 at high here. A project can still set its
own choice per level, as for any runtime.

With ranked fallbacks, a GLM role that is held moves down the project's `provider_ranking` like any other role. No other
role ever falls back to GLM: an endpoint belongs to the role that declares it.

## Turn it off

```bash
switchyard set-role-runtime syrd ops --cli claude --model claude-opus-5-6 --effort high
```

The `endpoint` may stay in the workflow document; only `claude-glm` uses it. Then remove the key, and cancel the plan on
z.ai's page if it is no longer wanted:

```fish
sudo -u switchyard-agent rm /home/switchyard-agent/.config/switchyard/glm-api.z.ai.key
```

`~/.claude-glm` can be deleted too once no role runs on GLM. Its `projects` and `skills` are links into `~/.claude`:
delete the directory itself (`rm -r ~/.claude-glm`), which removes the links and not what they point at.

## Read the usage

- **What is left of the plan, at z.ai:** <https://z.ai/manage-apikey/subscription>, signed in as the buyer. z.ai has no command
  for it. Token counts are on <https://z.ai/manage-apikey/billing>.
- **What a ticket used:** the board records tokens per ticket for a GLM role as it does for a Claude one.
- **Whether the plan is out:** `ticket-board-read holds` names the held role and when it is tried again.

## What happens at a limit

| z.ai says | Codes | What Switchyard does |
| --- | --- | --- |
| The 5-hour allowance is used up | 1308, 1316, 1318, 1320 | Holds the GLM roles, and only those, until the reset; ranked fallbacks take over |
| The weekly allowance is used up | 1310, 1317, 1319, 1321 | The same, until the weekly reset |
| Busy, or too many requests | 1302, 1305, 1313 | Nothing is held. Claude Code tries again by itself |
| The plan has expired, or there is no balance | 1309, 1113 | Nothing is held, because waiting does not help. The turn ends with z.ai's message |

z.ai gives reset times without a time zone. Switchyard reads them as Singapore time or UTC, whichever is the earliest
time still ahead and inside the limit's own window. If neither fits, it tries again on the usual schedule.

These codes are read only from a z.ai endpoint. At another seller, no limit message is recognised yet: nothing is held,
and the turn ends with that seller's own message.

## How it is kept apart from the Claude plan

- **The key** is read by a small proxy that starts with the pane and ends with it. Claude Code itself gets only a
  token for that proxy, and the proxy answers only connections from that Claude Code process. A command the model runs
  finds neither the key nor a usable token.
- **The Claude login** is not used. The pane has its own configuration directory, `~/.claude-glm`, with no login in it.
  Skills, memory and transcripts are links into `~/.claude`, so resume, `/clear` and token usage work as before.
- **The model:** the proxy refuses a request for any model but the role's own, and sends only to the declared endpoint.
- **Settings files:** the pane's address, model and separate configuration outrank every settings file, also those in the
  role's worktree. A role on this runtime cannot have a `--settings` argument of its own.
- **The other way round:** a `claude` or `claude-sdk` role never gets z.ai's address. If a settings file points Claude Code
  at z.ai, such a role refuses to start and names the file. z.ai's own setup instructions write one into
  `~/.claude/settings.json`: do not follow them for this account. The launcher also looks in the role's worktree
  (`.claude/settings.json` and `.claude/settings.local.json`) and at the `.claude/settings.local.json` of the checkout that
  worktree belongs to.
- **Nothing falls back silently:** with no endpoint, no model, no key for that endpoint, or an unsafe key file, the pane
  does not start.

One limit remains. The key file belongs to the account that runs the project, so a program written to read that
account's files could read it. Claude Code is told to refuse its Read and Edit tools and any shell command that names
the file, which stops accidents and ordinary commands, not a program made for the purpose.

## Differences from a `claude` pane

- `/login`, `/logout` and Claude's plugins are off, and `/model` accepts only the role's own model.
- Context is 1M tokens and Claude Code compacts just before that, as z.ai documents for GLM-5.4.
- Settings are copied from `~/.claude/settings.json` at each start, without those that choose a model, an address or a
  credential. A change there reaches a GLM pane at its next start.
