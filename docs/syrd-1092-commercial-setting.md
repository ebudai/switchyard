# The commercial setting, and the models a commercial project may use

> **Note (SYRD-1180):** The model-maker rule below was replaced by the host/provider rule: a commercial project uses no Chinese provider (and no unknown host), rather than going by who made the model.

Every project records whether it could make money: `commercial: yes` or `commercial: no`. Rules about which models a
project may use follow from that answer. There are two rules:

> A commercial project uses no model made by a Chinese company.
>
> A commercial project uses no provider, plan or model that uses the project's data for training.

The second has [a page of its own](syrd-1097-training-check.md). The first goes by who made the model, not by
who hosts it. GLM on an American host is still GLM.

## For the User

`switchyard new` asks **Is this project commercially viable?** and takes no unless you say yes. `--non-commercial` and
`--commercial` answer it without a question, and `--from` takes the artifact's own `project.commercial`, which either
flag overrides.

Only you change it, from your own account, with a reason that is kept:

```bash
pkexec switchyard set-commercial syrd no --reason "the code is public"
pkexec switchyard set-commercial porter yes --reason "it is being sold"
```

The Director and the roles cannot: the command takes only a `pkexec` elevation, and refuses a project's own account,
its role accounts and the board service. Each change is in root's rollout journal, with who and why. Changing a project
to `yes` lists every role, fallback and complexity level that no longer fits. It stops nothing; move those roles with
`switchyard set-role-runtime` and take the fallbacks and levels out.

`switchyard status` shows the setting, what breaks a rule, and which roles run a local model.

### A project made before this

Its record says nothing, which **counts as yes for every new choice**. Nothing that is running is stopped or refused a
start. `switchyard status` lists any role that breaks a rule, and `switchyard upgrade` prints the command to set it.

So on syrd, whose code is public and which will use GLM, run the first command above before moving any role to such a
model.

### A project in a VM

The record is the VM's root's. Set it there. The VM's admin account has no password for polkit to ask for, so reach
`pkexec` through its `sudo`:

```bash
switchyard vm sapi -- sudo pkexec switchyard set-commercial sapi no --reason "..."
```

Moving a project into its VM and back (`switchyard-project-vm-migrate`) carries it. Every role in a project VM can become the VM's root, so inside
a VM the record holds no better than the VM itself.

## The setting

It is one key in root's registry record, `/etc/switchyard/projects/<slug>.json`:

```json
"commercial": {"value": false, "reason": "the code is public", "by": "eric", "at": "2026-12-24T15:00:00Z"}
```

The project's launcher configuration was not used: the tenant owns it, so a role could edit it. The record is believed
only when root owns it and nobody else can write it. Missing, unreadable or not root's counts as commercial.

## Who made a model

`scripts/ticket_board/model_policy.py` holds one table of model families and their makers. A model is matched by its
name, whatever prefix a host puts before it (`z-ai/glm-5.4`, `together/deepseek-r1`, `us.anthropic.claude-...`). A
role with no model named takes its runtime's default maker: Claude Code's is Anthropic, Codex's OpenAI, agy's Google,
`claude-glm`'s Z.ai. Hermes has none, so on a commercial project a Hermes role names its model.

**A model whose maker is unknown is refused on a commercial project.** The User classifies it in
`/etc/switchyard/model-makers.json`, owned by root and not writable by others; a trailing `*` matches a prefix:

```json
{"models": {"mystery-9b": {"maker": "Nous Research", "chinese": false}, "far-*": {"maker": "Far Co", "chinese": true}}}
```

The file is read only for a model the built-in table does not know, so it cannot reclassify one it does.

**Local models are outside the rule** until the User decides otherwise: a model served on this host sends no code
anywhere. A role served by the local model service is shown as `local` in the status, and a Hermes complexity level
may name the model that service serves.

## Where it is checked

`model_policy.refusal` is the one check, and `model_policy.RULES` is where another rule goes. The table is for the first
rule; [the second](syrd-1097-training-check.md#what-happens) also looks at the account a role would use.

| Where a model is chosen | On a commercial project |
| --- | --- |
| `switchyard new` (wizard, `--role-cli`, `--from`) | refused before anything is created; the wizard asks again |
| `switchyard set-role-runtime`, `reconcile-role-models`, a stopped role's repair, the first-run re-pick | refused |
| `switchyard add-role` (new: `--model`) | refused |
| `ticket-board-workflow apply`, and the commands that compose a workflow (Router, research, plan gate, ...) | a newly chosen model is refused; one already there is carried along |
| Complexity levels (`set-complexity-config`) | the same; a stored level naming one is passed over at hand-off, and the ticket goes to the role on its own model |
| Fallbacks, listed and ranked | the listener passes over it and takes the next |
| The switch helper (a fallback or a level applied to a running pane) | refused, leaving the pane as it is; going back to the role's own model is not a choice on a project that records nothing |
| A role's start | refused only when the record says `yes`; a project that records nothing keeps running |

A setting nobody recorded counts as `yes` in every row but the last.

Not gated on their own: worker pool, ephemeral and bench slots, which copy a template role that was checked and are
checked again at their start when the record says `yes`; and the models Hermes uses for its own auxiliary calls, which
are set in Hermes's configuration.

A project provisioned by `switchyard resume-provision` records no setting, so it counts as commercial until set.
